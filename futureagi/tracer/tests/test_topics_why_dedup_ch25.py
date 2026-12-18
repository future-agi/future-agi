"""Live ClickHouse 25.3 proof that the Topics and Why readers handle
deduplicated (items_v1) span rows, inserted directly.

The Topics rows are the reader-surface set (``test_trajectory_surfaces_ch25``):
every conversation input of COMPACT is items_v1 (a preview in ``input``, its
items in ``trajectory_items``) and INLINE holds the same span ids as plain dev
rows. GONE holds COMPACT's spans without their items (lost, and old enough
not to be lagging). The Why rows are two runs whose LLM inputs and outputs
are long, deduplicated conversations, written the same three ways.

Each reader is read for COMPACT with the store READY and for INLINE with it
NOT_READY (the dev statement), and the values must be equal; under the kill
switch (KILLED) and with the items gone, a reader never shows a preview:

- ``transcript.load_turns`` keeps a unit it cannot read, flagged, with no
  text; the transcript endpoint says so (no 404), and the example cards keep
  their reading's words;
- the drain skips such a unit with its reason and never reads it;
- the cross view's example ask leaves it out;
- the Why example pair rebuilds each turn from its items, cut as the inline
  read cuts, and gives no example when a turn cannot be rebuilt.

A database without 040 runs the Why transcript read while NOT_READY.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from conftest import _ch_test_apply_v2_schema
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import TopicConfig, TopicConfigStatus, TopicSessionFact
from tracer.services.clickhouse.v2 import trajectory_hydration, trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)
from tracer.services.topics import transcript
from tracer.tests._topics import live, switch_on
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_trajectory_surfaces_ch25 import (
    _BASE,
    COMPACT,
    INLINE,
    OLD,
    PREVIEW,
    S1,
    S2,
    T0,
    T1,
    T3,
    T4,
    _Analytics,
    _conversation,
    _insert,
    _open,
    _rows,
    _span_id,
    _start,
)

pytestmark = pytest.mark.integration

READY = TrajectoryReadState.READY
NOT_READY = TrajectoryReadState.NOT_READY
KILLED = TrajectoryReadState.KILLED
READER = "tracer.services.clickhouse.v2.get_reader"
GONE = "7c000000-0000-4000-8000-0000000090e2"

WHY_COMPACT = "7c000000-0000-4000-8000-00000000a1c0"
WHY_INLINE = "7c000000-0000-4000-8000-00000000a11e"
WHY_GONE = "7c000000-0000-4000-8000-00000000a1e0"
WA = "7c7b0000-0000-4000-8000-0000000000a1"
WB = "7c7b0000-0000-4000-8000-0000000000b1"
# Longer than any preview, so a preview would show as a cut.
ASK_A = "Where is my refund for order 7? " + "It has been a week. " * 30
ASK_B = "Has my refund for order 9 gone out? " + "Still nothing. " * 30
FIRST = "Let me look that up for you. " + "Checking the ledger. " * 30
REPLY_A = "Your refund was sent on Monday. " + "It shows as paid. " * 30
REPLY_B = "Please confirm the refund to the customer. " + "Waiting on finance. " * 30
TOOL_REPLY = '{"result": "Refund sent Monday"}'


def _chat(*messages):
    return _conversation([{"role": role, "content": text} for role, text in messages])


ASKED_A = _chat(("system", "Be brief."), ("user", ASK_A))
ASKED_B = _chat(("system", "Be brief."), ("user", ASK_B))
LOOKING = _chat(("assistant", FIRST))
# (id, trace, kind, seconds, input, output): a conversation is compacted on
# WHY_COMPACT; a plain string stays inline everywhere.
WHY_SPANS = [
    ("wa1", WA, "llm", 0, ASKED_A, LOOKING),
    ("wa2", WA, "tool", 1, '{"order": 7}', TOOL_REPLY),
    ("wa3", WA, "llm", 2, _chat(("user", ASK_A)), _chat(("assistant", REPLY_A))),
    ("wb1", WB, "llm", 0, ASKED_B, LOOKING),
    ("wb2", WB, "tool", 1, '{"order": 9}', TOOL_REPLY),
    ("wb3", WB, "llm", 2, _chat(("user", ASK_B)), _chat(("assistant", REPLY_B))),
]
POINTER_COLUMNS = (
    "payload_encoding",
    "payload_envelope",
    "input_item_hashes",
    "output_item_hashes",
    "tool_def_hashes",
    "item_scope_id",
)


def _compact(project, scope, side):
    """One conversation side as items_v1: its template, hashes and items."""
    text, cuts = side
    gaps, hashes, items, pos = [], [], [], 0
    for start, end, _system in cuts:
        gaps.append(text[pos:start])
        content = text[start:end]
        digest = payload_checksum(content)
        hashes.append(digest)
        items.append(
            {
                "project_id": project,
                "scope_id": scope,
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
    return template, hashes, items


def _why_rows(project, *, compact):
    spans, items = [], []
    for name, trace, kind, seconds, inp, out in WHY_SPANS:
        row = {
            **{k: v for k, v in _BASE.items() if k not in ("input", "output")},
            "project_id": project,
            "id": _span_id(name),
            "trace_id": trace,
            "parent_span_id": "",
            "observation_type": kind,
            "name": f"{kind}.{name}",
            "start_time": _start(seconds),
            "end_time": _start(seconds + 1),
            "created_at": OLD,
            "trace_session_id": None,
            "status": "UNSET",
            "attrs_string": {},
            "attributes_extra": json.dumps({}),
            "input": inp if isinstance(inp, str) else inp[0],
            "output": out if isinstance(out, str) else out[0],
            "payload_encoding": "inline",
            "payload_envelope": "",
            "input_item_hashes": [],
            "output_item_hashes": [],
            "tool_def_hashes": [],
            "item_scope_id": "",
        }
        envelope = {}
        for side, value, column in (
            ("in", inp, "input"),
            ("out", out, "output"),
        ):
            if not compact or isinstance(value, str):
                continue
            template, hashes, side_items = _compact(project, trace, value)
            envelope[side] = template
            row[column] = PREVIEW
            row[f"{column}_item_hashes"] = hashes
            items.extend(side_items)
        if envelope:
            row.update(
                payload_encoding="items_v1",
                payload_envelope=json.dumps({"v": 2, **envelope}),
                item_scope_id=trace,
            )
        spans.append(row)
    return spans, items


@pytest.fixture(autouse=True)
def _fresh_state_cache():
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()
    with trajectory_sql.pinned_compacted_scope(True):
        yield
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()


@pytest.fixture(scope="module")
def ch():
    stack, database, http, native = _open("test_tw_dd_", _ch_test_apply_v2_schema)
    with stack:
        for project in (COMPACT, INLINE):
            spans, items = _rows(project)
            if items:
                _insert(http, "trajectory_items", items)
            _insert(http, "spans", spans)
        spans, _items = _rows(COMPACT)
        _insert(http, "spans", [{**row, "project_id": GONE} for row in spans])
        for project, compact in ((WHY_COMPACT, True), (WHY_INLINE, False)):
            spans, items = _why_rows(project, compact=compact)
            if items:
                _insert(http, "trajectory_items", items)
            _insert(http, "spans", spans)
        spans, _items = _why_rows(WHY_GONE, compact=True)
        _insert(http, "spans", spans)
        yield SimpleNamespace(
            database=database, http=http, native=native, analytics=_Analytics(native)
        )


def _insert_as(ch, project_id, *, items=True):
    """COMPACT's spans (and, with ``items``, their items) under another
    project: an API test's own project."""
    spans, stored = _rows(COMPACT)
    if items:
        moved = [{**row, "project_id": project_id} for row in stored]
        _insert(ch.http, "trajectory_items", moved)
    _insert(ch.http, "spans", [{**row, "project_id": project_id} for row in spans])


def _reader(ch, **returns):
    """A ``CHSpanReader`` over the private database that never closes the
    module's client; ``returns`` stubs reads that are not under test."""
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    class _Kept(CHSpanReader):
        def close(self):
            return None

    reader = _Kept.__new__(_Kept)
    reader._client = ch.http
    for name, value in returns.items():
        setattr(reader, name, lambda *_a, _value=value, **_kw: _value)
    return reader


@pytest.fixture
def loaders(ch, monkeypatch):
    """The Insights unit loaders read the private database."""
    from ee.agenthub.insights import units

    monkeypatch.setattr(units, "retained_spans", lambda _pid, spans: list(spans))
    monkeypatch.setattr(units, "_user_labels", lambda _ids: {})
    monkeypatch.setattr(READER, lambda: _reader(ch, source_arrivals_by_trace_ids={}))


# --------------------------------------------------------------------------- #
# Topics: load_turns
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("unit", "ids", "compacted"),
    [("traces", [T1, T3, T4], [T1, T3]), ("sessions", [S1, S2], [S1])],
)
def test_load_turns_items_v1_equals_inline_and_flags_what_it_cannot_read(
    ch, loaders, unit, ids, compacted
):
    def load(project, state):
        with pinned_read_state(state):
            return transcript.load_turns(project, unit, ids)

    compact = load(COMPACT, READY)
    assert compact == load(INLINE, NOT_READY)
    assert compact, "load_turns returned no unit"
    assert not any(t["content_unavailable"] for t in compact.values())
    assert all(PREVIEW not in t["content"] for t in compact.values())
    assert "what is the weather" in compact[compacted[0]]["content"]

    for project, state in ((COMPACT, KILLED), (GONE, READY)):
        unread = load(project, state)
        for unit_id in compacted:
            assert unread[unit_id]["content_unavailable"] is True, (state, unit_id)
            assert unread[unit_id]["content"] == ""
        if unit == "traces":
            # An inline root of the same project still reads.
            assert unread[T4]["content_unavailable"] is False
            assert "activity root" in unread[T4]["content"]
        assert all(PREVIEW not in t["content"] for t in unread.values())


# --------------------------------------------------------------------------- #
# Topics: the transcript endpoint and the example cards
# --------------------------------------------------------------------------- #
@pytest.fixture
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


def _read(client, project, unit_id):
    return client.get(
        "/tracer/topics/transcript/",
        {"project_id": str(project.id), "unit_id": unit_id, "lens": "want"},
    )


def _project(organization, workspace, name):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _fact(project, unit_id):
    at = datetime.now(UTC) - timedelta(days=1)
    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=unit_id,
        user_id="",
        started_at=at,
        last_seen_at=at,
        summary="Asked about the weather",
        lens_readings={"want": {"answer": "Know the weather", "label": "Weather"}},
        outcome="unresolved",
        sentiment=None,
        feeling="",
        failure_present=True,
        failure_mode="",
        signals={},
        no_tool=False,
        silent_failure=False,
        language="",
        quotes=[],
        broke_turn=None,
        metrics={},
        attrs={},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        reads=1,
        read_at=at,
    )


@pytest.mark.django_db
def test_transcript_endpoint_shows_a_deduplicated_session_or_says_it_cannot(
    ch, loaders, topics_on, auth_client, observe_project, organization, workspace
):
    live(observe_project)
    _insert_as(ch, str(observe_project.id))
    with pinned_read_state(NOT_READY):
        dev = transcript.load_turns(INLINE, "sessions", [S1])[S1]["content"]
    expected = transcript.parse_turns(dev, unit="sessions")

    with pinned_read_state(READY):
        shown = _read(auth_client, observe_project, S1)
    assert shown.status_code == 200, shown.content
    result = shown.json()["result"]
    assert result["turns"] == expected and expected
    assert result["content_unavailable"] is False
    assert result["text_missing"] is False
    assert PREVIEW not in json.dumps(result)

    # The kill switch: stored but unreadable is said so, never a 404 and
    # never the preview, though no reading exists for it.
    with pinned_read_state(KILLED):
        killed = _read(auth_client, observe_project, S1)
    assert killed.status_code == 200, killed.content
    result = killed.json()["result"]
    assert result["content_unavailable"] is True
    assert result["text_missing"] is True
    assert result["turns"] == [] and result["timeline"] == []
    assert PREVIEW not in json.dumps(result)

    # The items are gone, on a project that has them nowhere.
    lost = _project(organization, workspace, "Lost items")
    live(lost)
    _insert_as(ch, str(lost.id), items=False)
    with pinned_read_state(READY):
        gone = _read(auth_client, lost, S1)
    assert gone.status_code == 200, gone.content
    assert gone.json()["result"]["content_unavailable"] is True
    assert PREVIEW not in gone.content.decode()


@pytest.mark.django_db
def test_example_cards_read_a_deduplicated_ask_or_keep_the_reading(
    ch, loaders, observe_project
):
    from tracer.views.topics.sessions import _example_cards

    _insert_as(ch, str(observe_project.id))
    fact = _fact(observe_project, S1)

    with pinned_read_state(READY):
        [card] = _example_cards(observe_project, "sessions", [fact])
    with pinned_read_state(NOT_READY):
        dev = transcript.load_turns(INLINE, "sessions", [S1])[S1]["content"]
    ask, _reply, _broke = transcript.ask_and_reply(transcript.parse_turns(dev))
    assert card["ask"] == transcript.cut(ask, 200) and ask

    with pinned_read_state(KILLED):
        [card] = _example_cards(observe_project, "sessions", [fact])
    # Its reading's words, never the preview.
    assert card["ask"] == "Know the weather"


# --------------------------------------------------------------------------- #
# Topics: the drain
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("state", "read_ids", "skipped"),
    [
        (READY, {T1, T3, T4}, {}),
        (KILLED, {T4}, {"content_unavailable": 2}),
    ],
)
def test_the_drain_skips_a_unit_it_cannot_read_and_never_reads_it(
    ch, loaders, monkeypatch, organization, workspace, state, read_ids, skipped
):
    from ee.agenthub.topics import discover, drain, read
    from ee.agenthub.topics.tests.test_topics_2_drain import model_reading

    project = _project(organization, workspace, f"Drain {state}")
    TopicConfig.objects.create(
        project=project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        unit="traces",
        lenses=["want"],
    )
    _insert_as(ch, str(project.id))
    monkeypatch.setattr(drain, "_map_on", lambda organization: False)
    monkeypatch.setattr(drain, "_gate_denied", lambda organization_id: False)
    monkeypatch.setattr(drain, "_billing", lambda: None)
    monkeypatch.setattr(drain, "_unit_data", lambda *args: ({}, {}, {}))
    monkeypatch.setattr(discover, "_retention_cutoff", lambda project_id: None)
    seen = {}

    def read_unit(unit_text, lenses, **kwargs):
        seen[unit_text.unit_id] = unit_text.content
        return model_reading(lenses), "model"

    def embed_texts(texts, *, model=None, local_only=False):
        return np.array([[1.0, 0.0, 0.0] for _ in texts]), model or "hash-v1"

    monkeypatch.setattr(read, "read_unit", read_unit)
    monkeypatch.setattr(drain.embed, "embed_texts", embed_texts)

    with pinned_read_state(state):
        result = drain.drain_units(str(project.id), [T1, T3, T4], reason="backfill")

    assert set(seen) == read_ids
    assert all(text.strip() and PREVIEW not in text for text in seen.values())
    assert result["read"] == len(read_ids)
    assert result["failed"] == 0
    assert result["skipped"] == sum(skipped.values())
    assert result["skipped_reasons"] == skipped
    if state is READY:
        assert "what is the weather" in seen[T1]


# --------------------------------------------------------------------------- #
# Topics: the cross view's example ask
# --------------------------------------------------------------------------- #
def test_cross_asks_items_v1_equal_inline_and_leave_out_what_cannot_be_read(
    ch, loaders
):
    from tracer.services.topics import cross

    def asks(project, state):
        with pinned_read_state(state):
            return cross._asks(SimpleNamespace(id=project), "traces", [T1, T3, T4])

    compact = asks(COMPACT, READY)
    assert compact == asks(INLINE, NOT_READY)
    assert set(compact) == {T1, T3, T4}
    assert compact[T1] and all(PREVIEW not in a for a in compact.values())
    for project, state in ((COMPACT, KILLED), (GONE, READY)):
        # No ask rather than a blank or a preview: the card falls back.
        assert asks(project, state) == {T4: compact[T4]}


# --------------------------------------------------------------------------- #
# Why: the example pair
# --------------------------------------------------------------------------- #
PAIR = {"day": datetime(2026, 11, 20, tzinfo=UTC), "a_trace": WA, "b_trace": WB}
WINDOW = (T0 - timedelta(hours=1), T0 + timedelta(hours=1))
LABELS = ("Other models", "openai/gpt-5")


@pytest.fixture
def why(ch, monkeypatch):
    """``pairs._example`` on the private database: the statements through
    ``run``, the items through the analytics executor."""
    from tracer.services.clickhouse.v2 import query_service
    from tracer.services.why import pairs

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", lambda: ch.analytics)
    monkeypatch.setattr(pairs, "_deleted", lambda *args: False)

    def run(sql, params):
        return ch.analytics.execute_ch_query(sql, params).data

    def example(project, state):
        with pinned_read_state(state):
            return pairs._example(
                project, *WINDOW, PAIR, LABELS, pairs.ERROR_WORDS, run
            )

    return example


@pytest.mark.parametrize("chars", [None, 200, 1000])
def test_why_example_items_v1_equals_inline_cut_the_same(why, monkeypatch, chars):
    from tracer.services.clickhouse.v2.query_builders import why_behaviour

    if chars is not None:
        monkeypatch.setattr(why_behaviour, "MAX_TEXT_CHARS", chars)
    compact = why(WHY_COMPACT, READY)
    assert compact is not None
    assert compact == why(WHY_INLINE, NOT_READY)
    assert PREVIEW not in json.dumps(compact, default=str)
    if chars is None:
        before, after = compact["before"]["turns"], compact["after"]["turns"]
        assert [t["role"] for t in after] == ["user", "assistant", "tool", "assistant"]
        assert before[0]["text"].startswith("Where is my refund for order 7?")
        assert after[3]["text"].startswith("Please confirm the refund")
        # The differing reply is marked on both sides.
        assert before[3]["differs"] and after[3]["differs"]


def test_why_example_is_withheld_when_a_turn_cannot_be_rebuilt(why):
    # The kill switch and lost items: no example, never a preview.
    assert why(WHY_COMPACT, KILLED) is None
    assert why(WHY_GONE, READY) is None
    # Inline rows read the same under every state.
    dev = why(WHY_INLINE, NOT_READY)
    assert why(WHY_INLINE, READY) == dev
    assert why(WHY_INLINE, KILLED) == dev


def test_why_transcript_marks_each_side_it_cannot_rebuild(ch, monkeypatch):
    from tracer.services.clickhouse.v2 import query_service
    from tracer.services.why import pairs

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", lambda: ch.analytics)

    def run(sql, params):
        return ch.analytics.execute_ch_query(sql, params).data

    with pinned_read_state(READY):
        spans = pairs._transcript(WHY_GONE, *WINDOW, (WA, WB), run)
    assert len(spans) == len(WHY_SPANS)
    for span in spans:
        assert PREVIEW not in str(span["input_text"]) + str(span["output_text"])
        if span["observation_type"] == "llm":
            assert span.get("output_unavailable") is True
            assert span["output_text"] == ""
        else:
            # The tool's reply is inline: read as stored.
            assert span["output_text"] == TOOL_REPLY
            assert "output_unavailable" not in span
    firsts = [s for s in spans if s["observation_type"] == "llm"][::2]
    assert all(s.get("input_unavailable") is True for s in firsts)


# --------------------------------------------------------------------------- #
# Dormant: the Why transcript read runs on a database without 040
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def pre040():
    from tracer.tests.test_trajectory_dormant_ch25 import _apply_pre040_schema

    stack, _database, http, native = _open("test_tw_pre_", _apply_pre040_schema)
    with stack:
        spans, _items = _why_rows(WHY_INLINE, compact=False)
        # Rows as a release without 040 writes them: no pointer column.
        _insert(
            http,
            "spans",
            [
                {k: v for k, v in row.items() if k not in POINTER_COLUMNS}
                for row in spans
            ],
        )
        yield SimpleNamespace(analytics=_Analytics(native))


def test_flag_off_why_example_runs_without_040(pre040, monkeypatch):
    from tracer.services.why import pairs

    monkeypatch.setattr(pairs, "_deleted", lambda *args: False)

    def run(sql, params):
        return pre040.analytics.execute_ch_query(sql, params).data

    with pinned_read_state(NOT_READY):
        example = pairs._example(
            WHY_INLINE, *WINDOW, PAIR, LABELS, pairs.ERROR_WORDS, run
        )
    assert example is not None
    assert example["after"]["turns"][0]["text"].startswith("Has my refund")
    assert not any("payload_" in s for s in pre040.analytics.statements)
