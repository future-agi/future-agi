"""Reading Observe evidence for an import (``tracer.selectors.observe_evidence``):
a session reads as one exchange per trace, a call as its recorded transcript,
deleted sources stay out, and every part says what could not be read."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.selectors.observe_evidence import (
    MAX_TOOL_CALLS,
    MAX_TURNS,
    TOOL_ERROR_CHARS,
    TOOL_FIELD_CHARS,
    TURN_CHARS,
    observe_evidence,
    traces_in_sessions,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_INLINE,
    CONTENT_MISSING,
    TrajectoryHydrationUnavailable,
)
from tracer.utils.pii_scrubber import STRADDLE_CHARS

T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)


def _id() -> str:
    return str(uuid.uuid4())


def _root(trace_id, *, session=None, at=T0, kind="chain", **fields):
    return SimpleNamespace(
        trace_id=trace_id,
        trace_session_id=session,
        observation_type=kind,
        start_time=at,
        end_time=at + timedelta(seconds=3),
        input=fields.get("input", ""),
        output=fields.get("output", ""),
        attrs_string=fields.get("attrs", {}),
        attrs_number={},
        attrs_bool={},
        attributes_extra=fields.get("extra", ""),
    )


def _step(trace_id, name, *, kind="tool", status="OK", at=T0, **fields):
    text_in, text_out = fields.get("input", '{"q": 1}'), fields.get("output", "ok")
    return {
        "trace_id": trace_id,
        "id": _id(),
        "name": name,
        "observation_type": kind,
        "start_time": at,
        "status": status,
        "status_message": fields.get("message", ""),
        "input": text_in,
        "output": text_out,
        "input_chars": fields.get("input_chars", len(text_in)),
        "output_chars": fields.get("output_chars", len(text_out)),
    }


def _read(
    project, source_kind, ids, roots, activity=(), activity_error=None, span_traces=None
):
    """``observe_evidence`` over a stand-in reader. Each activity row's
    ``in_trace`` defaults to how many rows its trace has (nothing left out)."""
    rows = [dict(row) for row in activity]
    for row in rows:
        row.setdefault(
            "in_trace", sum(1 for r in rows if r["trace_id"] == row["trace_id"])
        )
    reader = MagicMock()
    reader.__enter__ = MagicMock(return_value=reader)
    reader.__exit__ = MagicMock(return_value=False)
    reader.roots_by_session_ids.return_value = roots
    reader.roots_by_trace_ids.return_value = roots
    reader.trace_ids_for_span_ids.return_value = span_traces or {}
    if activity_error is not None:
        reader.activity_by_trace_ids.side_effect = activity_error
    else:
        reader.activity_by_trace_ids.return_value = rows
    with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
        return observe_evidence(project, source_kind, ids), reader


def _label(organization, workspace, project):
    return AnnotationsLabels.objects.create(
        name=f"Label {uuid.uuid4().hex[:6]}",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        settings={},
        organization=organization,
        workspace=workspace,
        project=project,
    )


@pytest.fixture
def project(observe_project):
    return observe_project


@pytest.mark.django_db
class TestSessions:
    @pytest.mark.parametrize("kind", ["session", "trace"])
    def test_multiple_roots_use_the_first_root_like_trace_units(self, project, kind):
        trace, session = _id(), _id()
        key = session if kind == "session" else trace
        roots = [
            _root(trace, session=session, input="First question"),
            _root(
                trace,
                session=session,
                input="Later question",
                at=T0 + timedelta(seconds=1),
            ),
        ]
        found, _ = _read(project, kind, [key], roots)
        assert found[key].turns[0].text == "First question"
        assert found[key].session_id == session

    def test_one_exchange_per_trace_oldest_first(self, project):
        session, first, second = _id(), _id(), _id()
        roots = [
            _root(
                second,
                session=session,
                at=T0 + timedelta(minutes=1),
                input="Where is my refund?",
                output=json.dumps(
                    [
                        {"role": "user", "content": "Where is my refund?"},
                        {"role": "assistant", "content": "Issued again."},
                    ]
                ),
            ),
            _root(
                first,
                session=session,
                input='{"messages": []}',
                attrs={"input.value": "Refund order 42", "output.value": "Done."},
            ),
        ]

        found, reader = _read(project, "session", [session], roots)

        evidence = found[session]
        assert [(t.role, t.text) for t in evidence.turns] == [
            ("user", "Refund order 42"),
            ("agent", "Done."),
            ("user", "Where is my refund?"),
            ("agent", "Issued again."),
        ]
        assert evidence.trace_ids == (first, second)
        assert evidence.started_at == T0
        assert evidence.tool_calls == ()
        reader.roots_by_session_ids.assert_called_once_with(
            [session], project_id=str(project.id), first_per_trace=True
        )

    def test_keyed_by_the_id_as_asked(self, project):
        session = uuid.uuid4()
        roots = [_root(_id(), session=str(session), input="hi", output="hello")]

        found, _ = _read(project, "session", [session.hex], roots)

        assert list(found) == [session.hex]

    def test_an_id_with_nothing_retained_is_absent(self, project):
        found, _ = _read(project, "session", [_id()], [])

        assert found == {}

    def test_a_deleted_trace_stays_out(self, observe_project, project):
        session = _id()
        deleted = Trace.objects.create(project=observe_project, name="gone")
        Trace.objects.filter(id=deleted.id).update(deleted=True)
        roots = [
            _root(str(deleted.id), session=session, input="secret", output="x"),
            _root(_id(), session=session, input="kept", output="y"),
        ]

        found, _ = _read(project, "session", [session], roots)

        assert [t.text for t in found[session].turns] == ["kept", "y"]


def _unread(root, *sides):
    """``root`` as the reader hands back a compacted span whose ``sides``
    could not be read in full: each holds only its stored preview."""
    root.content_state = tuple(
        CONTENT_MISSING if side in sides else CONTENT_INLINE
        for side in ("input", "output")
    )
    return root


@pytest.mark.django_db
class TestContentUnavailable:
    def test_a_preview_side_makes_the_transcript_unreadable(self, project):
        session = _id()
        roots = [
            _root(_id(), session=session, input="Refund order 42", output="Done."),
            _unread(
                _root(
                    _id(),
                    session=session,
                    at=T0 + timedelta(minutes=1),
                    input="Where is my refund?",
                    output="stored preview",
                ),
                "output",
            ),
        ]

        found, _ = _read(project, "session", [session], roots)

        # No turn is read from a preview, nor from the rest of the session.
        evidence = found[session]
        assert evidence.transcript_unreadable is True
        assert evidence.turns == ()

    def test_an_exact_attribute_stands_in_for_a_preview_side(self, project):
        trace = _id()
        roots = [
            _unread(
                _root(
                    trace,
                    input="stored preview",
                    output="Done.",
                    attrs={"input.value": "Refund order 42"},
                ),
                "input",
            )
        ]

        found, _ = _read(project, "trace", [trace], roots)

        evidence = found[trace]
        assert evidence.transcript_unreadable is False
        assert [(t.role, t.text) for t in evidence.turns] == [
            ("user", "Refund order 42"),
            ("agent", "Done."),
        ]

    @staticmethod
    def _read_with_children(project, trace, roots, children):
        """``observe_evidence`` over one trace whose wrapper root has no text,
        so its turns come from ``children`` (the child fallback read)."""
        reader = MagicMock()
        reader.__enter__ = MagicMock(return_value=reader)
        reader.__exit__ = MagicMock(return_value=False)
        reader.roots_by_trace_ids.return_value = roots
        reader.trace_ids_for_span_ids.return_value = {}
        reader.activity_by_trace_ids.return_value = []
        reader.list_by_trace_ids.return_value = children
        with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
            return observe_evidence(project, "trace", [trace])

    @staticmethod
    def _child(trace, **fields):
        child = _root(trace, kind="llm", **fields)
        child.parent_span_id = _id()
        return child

    def test_a_child_turn_is_read_when_its_content_is_full(self, project):
        trace = _id()
        child = self._child(trace, input="Where is my refund?", output="Refunded.")

        found = self._read_with_children(project, trace, [_root(trace)], [child])

        assert [(t.role, t.text) for t in found[trace].turns] == [
            ("user", "Where is my refund?"),
            ("agent", "Refunded."),
        ]

    def test_a_large_trace_leaves_the_others_their_child_turns(self, project):
        large, small = sorted([_id(), _id()])

        def child(trace, minute, kind, **fields):
            span = _root(trace, kind=kind, at=T0 + timedelta(minutes=minute), **fields)
            span.parent_span_id = _id()
            return span

        # The large trace sorts first and starts with more tool spans than both
        # traces' share together.
        stored = [
            *(child(large, minute, "tool") for minute in range(100)),
            child(large, 100, "llm", input="Refund order 42", output="Refunded."),
            child(small, 0, "llm", input="Where is my order?", output="On its way."),
        ]

        def list_by_trace_ids(
            trace_ids,
            *,
            limit=None,
            child_types=None,
            limit_per_trace=None,
            **_scope,
        ):
            rows = []
            for trace_id in sorted(trace_ids):
                spans = [
                    span
                    for span in stored
                    if span.trace_id == trace_id
                    and (child_types is None or span.observation_type in child_types)
                ]
                rows.extend(spans[:limit_per_trace])
            return rows[:limit]

        reader = MagicMock()
        reader.__enter__ = MagicMock(return_value=reader)
        reader.__exit__ = MagicMock(return_value=False)
        reader.roots_by_trace_ids.return_value = [_root(large), _root(small)]
        reader.trace_ids_for_span_ids.return_value = {}
        reader.activity_by_trace_ids.return_value = []
        reader.list_by_trace_ids.side_effect = list_by_trace_ids
        with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
            found = observe_evidence(project, "trace", [large, small])

        assert [t.text for t in found[large].turns] == ["Refund order 42", "Refunded."]
        assert [t.text for t in found[small].turns] == [
            "Where is my order?",
            "On its way.",
        ]

    def test_a_child_turn_is_not_read_from_a_preview(self, project):
        trace = _id()
        child = _unread(
            self._child(trace, input="Where is my refund?", output="stored preview"),
            "output",
        )

        found = self._read_with_children(project, trace, [_root(trace)], [child])

        # The child's output is only its stored preview: no turn is kept.
        assert found[trace].turns == ()

    def test_items_not_readable_yet_are_raised_not_read_as_previews(self, project):
        reader = MagicMock()
        reader.__enter__ = MagicMock(return_value=reader)
        reader.__exit__ = MagicMock(return_value=False)
        reader.roots_by_session_ids.side_effect = TrajectoryHydrationUnavailable(
            "items_not_yet_visible"
        )

        with (
            patch("tracer.services.clickhouse.v2.get_reader", return_value=reader),
            pytest.raises(TrajectoryHydrationUnavailable),
        ):
            observe_evidence(project, "session", [_id()])


@pytest.mark.django_db
class TestCalls:
    def test_a_call_reads_its_transcript_without_tool_messages(self, project):
        call = _id()
        transcript = [
            {"role": "user", "content": "I was charged twice."},
            {"role": "tool_calls", "content": "lookup_order"},
            {"role": "assistant", "content": "Let me check."},
        ]
        roots = [
            _root(
                call,
                kind="conversation",
                extra=json.dumps({"provider_transcript": transcript}),
            )
        ]

        found, reader = _read(project, "call", [call], roots)

        assert [(t.role, t.text, t.at) for t in found[call].turns] == [
            ("user", "I was charged twice.", None),
            ("agent", "Let me check.", None),
        ]
        reader.roots_by_trace_ids.assert_called_once_with(
            [call], project_id=str(project.id), include_heavy=True
        )

    def test_a_transcript_kept_as_a_string_is_read(self, project):
        """As collector ingest stores a Retell call: a JSON string in
        attrs_string, here a voicemail where only the caller's side spoke."""
        call = _id()
        greeting = "Hi. You've reached the front desk. Please leave a message."
        roots = [
            _root(
                call,
                kind="conversation",
                attrs={
                    "provider_transcript": json.dumps(
                        [{"role": "user", "content": greeting}]
                    ),
                    "conversation.transcript.0.message.role": "user",
                    "conversation.transcript.0.message.content": greeting,
                    "raw_log": json.dumps({"call_id": "c1"}),
                },
                extra="{}",
            )
        ]

        found, _ = _read(project, "call", [call], roots)

        assert [(t.role, t.text) for t in found[call].turns] == [("user", greeting)]

    def test_a_trace_that_is_not_a_call_is_never_read_as_one(self, project):
        trace = _id()
        roots = [_root(trace, kind="chain", input="hi", output="hello")]

        found, _ = _read(project, "call", [trace], roots)

        assert found == {}


@pytest.mark.django_db
class TestTraces:
    """An SDK agent's trace with no session and no conversation root."""

    def test_reads_as_one_exchange_from_its_root(self, project):
        trace = _id()
        roots = [
            _root(
                trace,
                kind="chain",
                attrs={
                    "input.value": "Cancel order 7",
                    "output.value": "Cancelled order 8.",
                },
            )
        ]

        found, reader = _read(project, "trace", [trace], roots)

        evidence = found[trace]
        assert [(t.role, t.text) for t in evidence.turns] == [
            ("user", "Cancel order 7"),
            ("agent", "Cancelled order 8."),
        ]
        assert evidence.trace_ids == (trace,)
        assert evidence.transcript_unreadable is False
        # The root's own input and output are enough: no raw call log is read.
        reader.roots_by_trace_ids.assert_called_once_with(
            [trace], project_id=str(project.id), include_heavy=False
        )

    def test_its_tool_calls_are_read_as_a_calls_are(self, project):
        trace = _id()
        roots = [_root(trace, kind="agent", input="Refund 42", output="Refunded.")]

        found, _ = _read(
            project,
            "trace",
            [trace],
            roots,
            activity=[_step(trace, "issue_refund", status="ERROR", message="denied")],
        )

        [call] = found[trace].tool_calls
        assert (call.name, call.failed) == ("issue_refund", True)

    def test_conversation_root_is_reread_heavy_when_read_as_trace(self, project):
        call = _id()
        transcript = json.dumps(
            [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
            ]
        )
        roots = [
            _root(
                call,
                kind="conversation",
                attrs={"provider_transcript": transcript},
            )
        ]

        found, reader = _read(project, "trace", [call], roots)

        assert call in found
        assert [(t.role, t.text) for t in found[call].turns] == [
            ("user", "hi"),
            ("agent", "hello"),
        ]
        assert reader.roots_by_trace_ids.call_count == 2
        assert reader.roots_by_trace_ids.call_args.kwargs["include_heavy"] is True

    def test_a_deleted_trace_stays_out(self, observe_project, project):
        deleted = Trace.objects.create(project=observe_project, name="gone")
        Trace.objects.filter(id=deleted.id).update(deleted=True)
        roots = [_root(str(deleted.id), kind="chain", input="secret", output="x")]

        found, _ = _read(project, "trace", [str(deleted.id)], roots)

        assert found == {}


@pytest.mark.django_db
class TestToolCalls:
    def test_tool_calls_with_their_inputs_outputs_and_failures(self, project):
        session, trace = _id(), _id()
        roots = [_root(trace, session=session, input="refund", output="ok")]
        activity = [
            _step(
                trace,
                "lookup_order",
                input='{"order": 42}',
                output='{"refunded": true}',
            ),
            _step(
                trace,
                "issue_refund",
                status="ERROR",
                at=T0 + timedelta(seconds=1),
                message="already refunded",
            ),
            _step(trace, "llm", kind="llm", status="ERROR"),
        ]

        found, reader = _read(project, "session", [session], roots, activity)

        calls = found[session].tool_calls
        assert [(c.name, c.failed, c.error) for c in calls] == [
            ("lookup_order", False, ""),
            ("issue_refund", True, "already refunded"),
        ]
        assert calls[0].input == '{"order": 42}'
        assert calls[0].output == '{"refunded": true}'
        assert (
            reader.activity_by_trace_ids.call_args.kwargs["per_trace"] == MAX_TOOL_CALLS
        )

    def test_unreadable_tool_calls_read_as_none_not_as_no_calls(self, project):
        session = _id()
        roots = [_root(_id(), session=session, input="hi", output="hello")]

        found, _ = _read(
            project, "session", [session], roots, activity_error=RuntimeError("CH")
        )

        assert found[session].tool_calls is None
        assert found[session].turns

    def test_cut_values_say_so(self, project):
        session, trace = _id(), _id()
        roots = [_root(trace, session=session, input="x", output="y")]
        activity = [
            _step(trace, "search", input_chars=TOOL_FIELD_CHARS + 1, output_chars=1)
        ]
        activity += [
            _step(trace, f"t{i}", at=T0 + timedelta(seconds=i + 1))
            for i in range(MAX_TOOL_CALLS - 1)
        ]
        # The trace held more steps than the read returned.
        for row in activity:
            row["in_trace"] = MAX_TOOL_CALLS + 5

        found, _ = _read(project, "session", [session], roots, activity)

        evidence = found[session]
        assert evidence.tool_calls[0].input_truncated is True
        assert evidence.tool_calls[0].output_truncated is False
        assert evidence.tool_calls_truncated is True


@pytest.mark.django_db
def test_a_cut_never_keeps_part_of_a_personal_value(project):
    session, trace = _id(), _id()
    email = "jane.doe@example.com"
    # The turn's cut and the tool field's cut each fall inside the address.
    words = ("word " * 1000)[: TURN_CHARS - 5]
    turn = words + " " + email + " and more"
    field = words + " " + email + " tail"
    roots = [_root(trace, session=session, input=turn, output="ok")]
    activity = [_step(trace, "search", input=field)]

    found, reader = _read(project, "session", [session], roots, activity)

    evidence = found[session]
    assert evidence.turns[0].text == words.rstrip()
    assert evidence.turns[0].truncated is True
    assert evidence.tool_calls[0].input == words.rstrip()
    assert evidence.tool_calls[0].input_truncated is True
    # A tool field is read past its cut, so a value the cut splits is seen whole.
    read = reader.activity_by_trace_ids.call_args.kwargs
    assert read["field_chars"] == TOOL_FIELD_CHARS + STRADDLE_CHARS
    # Evidence counts no media, so no compacted step is read for it.
    assert read["count_media"] is False


@pytest.mark.django_db
def test_a_tool_error_is_cut_clear_of_a_personal_value(project):
    session, trace = _id(), _id()
    email = "jane.doe@example.com"
    # The error's cut falls inside the address, as a provider error that echoes
    # the user's input would put it.
    words = ("word " * 100)[: TOOL_ERROR_CHARS - 5]
    roots = [_root(trace, session=session, input="q", output="a")]
    activity = [
        _step(trace, "search", status="ERROR", message=words + " " + email + " tail")
    ]

    found, reader = _read(project, "session", [session], roots, activity)

    assert found[session].tool_calls[0].error == words.rstrip()
    # The read takes the error past its cut, so cut_clear sees the address whole.
    read = reader.activity_by_trace_ids.call_args.kwargs
    assert read["error_chars"] == TOOL_ERROR_CHARS + STRADDLE_CHARS


@pytest.mark.django_db
def test_long_turns_and_many_turns_are_cut(project):
    session = _id()
    roots = [
        _root(
            _id(),
            session=session,
            at=T0 + timedelta(seconds=i),
            input=f"q{i}",
            output="a",
        )
        for i in range(MAX_TURNS)
    ]
    roots[0].input = "word " * (TURN_CHARS // 5 + 5)

    found, _ = _read(project, "session", [session], roots)

    evidence = found[session]
    assert len(evidence.turns) == MAX_TURNS
    assert evidence.turns_truncated is True
    assert evidence.turns[0].truncated is True
    assert len(evidence.turns[0].text) == TURN_CHARS
    # The first and last turns stay; the middle is left out and counted.
    assert evidence.turns[-1].text == "a"
    assert evidence.turns_omitted == 2 * MAX_TURNS - MAX_TURNS


@pytest.mark.django_db
def test_media_never_enters_the_text(project):
    session = _id()
    blob = "data:image/png;base64," + "A" * 300
    roots = [_root(_id(), session=session, input=f"see {blob}", output="ok")]

    found, _ = _read(project, "session", [session], roots)

    assert found[session].turns[0].text == "see [media]"


@pytest.mark.django_db
def test_labels_on_the_session_and_its_traces_are_input_evidence(
    organization, workspace, observe_project, trace_session, user
):
    trace = Trace.objects.create(
        project=observe_project, session=trace_session, name="turn"
    )
    label = AnnotationsLabels.objects.create(
        name="Resolved",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        settings={},
        organization=organization,
        workspace=workspace,
        project=observe_project,
    )
    for target in ({"trace_session": trace_session}, {"trace": trace}):
        Score.no_workspace_objects.create(
            source_type="trace_session" if "trace_session" in target else "trace",
            label=label,
            value={"value": "down"},
            notes="promised a second refund",
            annotator=user,
            organization=organization,
            workspace=workspace,
            **target,
        )
    session = str(trace_session.id)
    roots = [_root(str(trace.id), session=session, input="hi", output="ok")]

    found, _ = _read(observe_project, "session", [session], roots)

    assert sorted((lab.target, lab.notes) for lab in found[session].labels) == [
        ("session", "promised a second refund"),
        ("trace", "promised a second refund"),
    ]
    assert found[session].labels[0].value == {"value": "down"}


@pytest.mark.django_db
def test_exactly_the_cap_is_not_called_truncated(project):
    session, trace = _id(), _id()
    roots = [_root(trace, session=session, input="x", output="y")]
    activity = [
        _step(trace, f"t{i}", at=T0 + timedelta(seconds=i))
        for i in range(MAX_TOOL_CALLS)
    ]

    found, _ = _read(project, "session", [session], roots, activity)

    assert len(found[session].tool_calls) == MAX_TOOL_CALLS
    assert found[session].tool_calls_truncated is False


@pytest.mark.django_db
def test_an_unparseable_transcript_reads_as_unreadable(project):
    call = _id()
    roots = [
        _root(
            call,
            kind="conversation",
            attrs={"provider_transcript": "[{not json"},
            extra="{}",
        )
    ]

    found, _ = _read(project, "call", [call], roots)

    assert found[call].turns == ()
    assert found[call].transcript_unreadable is True


def _lc(cls: str, kind: str | None, content: str) -> dict:
    """A LangChain message serialised as a constructor object, as ``dumpd``
    writes it, with its ``type`` in ``kwargs``; None leaves the type out."""
    kwargs = {"content": content}
    if kind is not None:
        kwargs["type"] = kind
    return {
        "lc": 1,
        "type": "constructor",
        "id": ["langchain", "schema", "messages", cls],
        "kwargs": kwargs,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("output", "reply"),
    [
        (
            {
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello"},
                ]
            },
            "hello",
        ),
        (
            [{"role": "user", "content": "hi"}, {"role": "model", "content": "hey"}],
            "hey",
        ),
        ([{"role": "user", "content": "only the user spoke"}], None),
        (
            [{"role": "user", "content": "hi"}, {"role": "assistant", "content": None}],
            None,
        ),
        ({"content": "plain reply"}, "plain reply"),
        (
            {
                "messages": [
                    {"type": "human", "content": "What is our refund policy?"},
                    {"type": "ai", "content": "Refunds take 7 days."},
                    {"type": "human", "content": "And for gift cards?"},
                    {"type": "ai", "content": "14 days."},
                ]
            },
            "14 days.",
        ),
        ([{"type": "human", "content": "What is our refund policy?"}], None),
        (
            [
                {"type": "human", "content": "hi"},
                {"type": "AIMessageChunk", "content": "hey"},
            ],
            "hey",
        ),
        (
            {
                "messages": [
                    _lc("HumanMessage", "human", "hi"),
                    _lc("AIMessageChunk", "AIMessageChunk", "hey"),
                ]
            },
            "hey",
        ),
        (
            [_lc("HumanMessage", "human", "hi"), _lc("AIMessage", "ai", "hello")],
            "hello",
        ),
        (
            [
                _lc("SystemMessage", "system", "be brief"),
                _lc("HumanMessage", "human", "hi"),
            ],
            None,
        ),
        ([_lc("HumanMessage", None, "hi"), _lc("AIMessageChunk", None, "hey")], "hey"),
        (
            [
                _lc("HumanMessage", "human", "hi"),
                {
                    "lc": 1,
                    "type": "constructor",
                    "id": ["langchain", "schema", "messages", "ChatMessage"],
                    "kwargs": {"content": "hello", "type": "chat", "role": "assistant"},
                },
            ],
            "hello",
        ),
        (
            [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "parts": [{"type": "text", "content": "Summary"}],
                    "finish_reason": "stop",
                },
            ],
            "Summary",
        ),
        ([{"role": "model", "parts": [{"text": "Hi"}, {"text": "there"}]}], "Hi there"),
        (
            [
                {
                    "role": "assistant",
                    "parts": [{"type": "text", "content": {"refund_days": 14}}],
                }
            ],
            '{"refund_days": 14}',
        ),
        ([{"role": "model", "parts": [{"text": 42}]}], "42"),
        (
            [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "parts": [{"type": "tool_call", "name": "lookup"}],
                },
            ],
            None,
        ),
        (
            {
                "messages": [{"role": "user", "content": "Refund policy?"}],
                "output": "14 days.",
            },
            "14 days.",
        ),
        (
            {
                "messages": [{"role": "user", "content": "Refund policy?"}],
                "answer": "14 days.",
            },
            "14 days.",
        ),
        ({"messages": [{"role": "user", "content": "Refund policy?"}]}, None),
        ({"role": "user", "content": "What is our refund policy?"}, None),
        ({"role": "assistant", "content": "14 days."}, "14 days."),
        ({"type": "human", "content": "What is our refund policy?"}, None),
        (_lc("HumanMessage", "human", "What is our refund policy?"), None),
        (_lc("AIMessage", "ai", "hello"), "hello"),
        ({"output": {"role": "user", "content": "What is our refund policy?"}}, None),
        ({"role": "assistant", "text": "A"}, "A"),
        ({"role": "assistant", "output": "A"}, "A"),
        ({"role": "user", "text": "Q"}, None),
        ({"input": "Q"}, None),
        ({"input": "Q", "output": None}, None),
        ({"role": "Assistant", "content": "14 days."}, "14 days."),
        ({"role": "Researcher", "output": "A"}, "A"),
        ({"role": "system", "content": "be brief"}, None),
    ],
    ids=[
        "messages-object",
        "gemini-model-role",
        "no-agent-message",
        "null-content",
        "content-key",
        "langchain-typed",
        "langchain-typed-no-agent-message",
        "langchain-typed-chunk",
        "langgraph-constructor-messages",
        "langchain-constructor-array",
        "langchain-constructor-no-agent-message",
        "langchain-constructor-id-fallback",
        "langchain-chat-message-role",
        "otel-parts",
        "gemini-parts",
        "otel-parts-object-content",
        "gemini-parts-number",
        "tool-call-parts-only",
        "messages-object-falls-through-to-output",
        "messages-object-falls-through-to-answer",
        "messages-object-no-agent-no-field",
        "single-user-message",
        "single-agent-message",
        "single-langchain-human",
        "single-constructor-human",
        "single-constructor-ai",
        "nested-user-message",
        "agent-message-text-field",
        "agent-message-output-field",
        "user-message-text-field",
        "question-only",
        "question-and-null-output",
        "capitalised-agent-role",
        "unknown-role-agent-field",
        "single-system-message",
    ],
)
def test_the_agent_turn_never_holds_the_users_words(project, output, reply):
    session = _id()
    roots = [_root(_id(), session=session, input="hi", output=json.dumps(output))]

    found, _ = _read(project, "session", [session], roots)

    agent = [t.text for t in found[session].turns if t.role == "agent"]
    assert agent == ([reply] if reply else [])


@pytest.mark.django_db
def test_a_deeply_nested_output_reads_as_its_raw_text(project):
    session = _id()
    deep = "[" * 5000 + "]" * 5000
    roots = [_root(_id(), session=session, input="hi", output=deep)]

    found, _ = _read(project, "session", [session], roots)

    agent = [t.text for t in found[session].turns if t.role == "agent"]
    assert len(agent) == 1 and agent[0].startswith("[[[")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("output", "reply"),
    [
        ({"input": "What is our refund policy?", "answer": "14 days."}, "14 days."),
        ({"query": "What is our refund policy?", "result": "14 days."}, "14 days."),
        ({"input": "Q", "response": "S"}, "S"),
        ({"output": "done"}, "done"),
        (
            {
                "messages": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello"},
                ],
                "output": "not the reply",
            },
            "hello",
        ),
        ({"input": "Q", "query": "q", "score": 1}, '{"score": 1}'),
        (["doc one", "doc two"], None),
        ([{"type": "text", "text": "Refund issued"}], None),
        ({"messages": ["doc one", "doc two"]}, None),
        ([{"type": "function", "name": "lookup"}], None),
        ({"input": "Q", "output": {"answer": "A"}}, "A"),
        ({"input": "Q", "foo": 1}, '{"foo": 1}'),
        ({"input": "Q", "output": [{"input": "Q", "output": "A"}]}, "A"),
        ([{"input": "Q", "output": "A"}], "A"),
        (
            {"input": "Q", "result": {"score": 1, "request": {"query": "Q"}}},
            '{"score": 1, "request": {}}',
        ),
        (
            {
                "text": {"format": {"type": "text"}},
                "output": [{"role": "assistant", "content": "Hi"}],
            },
            "Hi",
        ),
        ({"id": 7, "name": "Ada", "role": "admin"}, None),
        (
            {
                "text": {"format": {"type": "text"}},
                "output": [{"type": "function_call", "name": "f", "arguments": "{}"}],
            },
            None,
        ),
    ],
    ids=[
        "input-answer",
        "query-result",
        "input-response",
        "output-key",
        "messages-before-fields",
        "no-agent-field",
        "role-less-array",
        "content-parts",
        "role-less-messages",
        "typed-items-without-content",
        "nested-agent-field",
        "question-dropped-from-raw",
        "nested-array-item-reply",
        "top-level-array-item-reply",
        "query-dropped-at-every-depth",
        "responses-api-shape",
        "unknown-role-raw",
        "responses-no-assistant-item-raw",
    ],
)
def test_an_output_gives_an_agent_field_or_its_raw_text(project, output, reply):
    """An object that is not a chat gives its first agent field (content, text,
    message, output, answer, result, response), never ``input`` or ``query``;
    a field ingest parsed into an object or array is read as an output is. An
    array is a chat only when an item is a message. None: the raw output; an
    object's raw output leaves out its ``input`` and ``query``."""
    session, raw = _id(), json.dumps(output)
    roots = [_root(_id(), session=session, input="Q", output=raw)]

    found, _ = _read(project, "session", [session], roots)

    agent = [t.text for t in found[session].turns if t.role == "agent"]
    assert agent == [raw if reply is None else reply]
    assert all("Q" not in text for text in agent)


@pytest.mark.django_db
def test_a_parts_only_question_and_no_output_never_read_null(project):
    """A user message with no content reads the text of its parts, and
    nothing when no part holds text; no output reads as no agent turn."""
    session = _id()
    asked = [{"role": "user", "parts": [{"type": "text", "content": "Refund?"}]}]
    unread = [{"role": "user", "parts": [{"type": "tool_call", "name": "lookup"}]}]
    roots = [
        _root(_id(), session=session, input=json.dumps(asked), output=None),
        _root(
            _id(),
            session=session,
            at=T0 + timedelta(minutes=1),
            input=json.dumps(unread),
            output=None,
        ),
    ]

    found, _ = _read(project, "session", [session], roots)

    assert [(t.role, t.text) for t in found[session].turns] == [("user", "Refund?")]


@pytest.mark.django_db
def test_span_labels_are_read_through_their_trace(
    organization, workspace, observe_project, user
):
    """A span's annotation often leaves trace_id empty; it belongs to the
    source whose trace holds the span."""
    trace = Trace.objects.create(project=observe_project, name="turn")
    span = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=observe_project,
        trace=trace,
        name="lookup",
        observation_type="tool",
        start_time=T0,
    )
    label = _label(organization, workspace, observe_project)
    Score.no_workspace_objects.create(
        source_type="observation_span",
        observation_span=span,
        label=label,
        value={"value": "down"},
        notes="looked up the wrong order",
        annotator=user,
        organization=organization,
        workspace=workspace,
        tracer_project_id=observe_project.id,
    )
    call = str(trace.id)
    roots = [_root(call, kind="conversation", attrs={"provider_transcript": "[]"})]

    found, reader = _read(
        observe_project, "call", [call], roots, span_traces={span.id: call}
    )

    assert [(lab.target, lab.notes) for lab in found[call].labels] == [
        ("span", "looked up the wrong order")
    ]
    reader.trace_ids_for_span_ids.assert_called_once_with(
        [span.id], project_id=str(observe_project.id)
    )


@pytest.mark.django_db
def test_labels_of_another_project_stay_out(
    organization, workspace, observe_project, trace_session, user
):
    other = Project.objects.create(
        name="Other",
        organization=organization,
        workspace=workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    trace = Trace.objects.create(
        project=observe_project, session=trace_session, name="t"
    )
    Score.no_workspace_objects.create(
        source_type="trace",
        trace=trace,
        label=_label(organization, workspace, other),
        value={"value": "up"},
        notes="from the other project",
        annotator=user,
        organization=organization,
        workspace=workspace,
        tracer_project_id=other.id,
    )
    session = str(trace_session.id)
    roots = [_root(str(trace.id), session=session, input="hi", output="ok")]

    found, _ = _read(observe_project, "session", [session], roots)

    assert found[session].labels == ()


@pytest.mark.django_db
def test_a_late_failed_tool_call_survives_the_cap(project):
    session, trace = _id(), _id()
    roots = [_root(trace, session=session, input="x", output="y")]
    activity = [
        _step(trace, f"t{i}", at=T0 + timedelta(seconds=i))
        for i in range(MAX_TOOL_CALLS + 20)
    ]
    activity.append(
        _step(
            trace,
            "refund",
            status="ERROR",
            at=T0 + timedelta(hours=1),
            message="already refunded",
        )
    )

    found, _ = _read(project, "session", [session], roots, activity)

    calls = found[session].tool_calls
    assert len(calls) == MAX_TOOL_CALLS
    assert (calls[-1].name, calls[-1].failed) == ("refund", True)
    assert [c.at for c in calls] == sorted(c.at for c in calls)
    assert found[session].tool_calls_truncated is True


def _unit(session):
    """A trace's root as ``trace_units`` reads it, in ``session`` or in none."""
    return SimpleNamespace(observation_type="chain", session_id=session, start_time=T0)


class TestTracesInSessions:
    """Which of an environment's imported traces are in which of its imported
    sessions: read from each trace's root and the sessions' consolidation, and
    matched by id however each id is written."""

    def _ask(self, units, survivors, trace_ids, session_ids):
        reader = MagicMock()
        reader.__enter__ = MagicMock(return_value=reader)
        reader.__exit__ = MagicMock(return_value=False)
        reader.trace_units.return_value = units
        reader.remap_groups.return_value = survivors
        with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
            return traces_in_sessions("p", trace_ids, session_ids), reader

    def test_a_trace_is_paired_only_with_its_own_session(self):
        session, other = _id(), _id()
        inside, elsewhere, alone = _id(), _id(), _id()
        units = {inside: _unit(session), elsewhere: _unit(other), alone: _unit(None)}

        pairs, reader = self._ask(units, {}, [inside, elsewhere, alone], [session])

        assert pairs == {(inside, session)}
        reader.trace_units.assert_called_once_with(
            [inside, elsewhere, alone], project_id="p"
        )

    def test_ids_match_however_they_are_written(self):
        session, trace = _id(), _id()

        pairs, _ = self._ask(
            {trace: _unit(session)}, {}, [trace.upper()], [session.upper()]
        )

        assert pairs == {(trace.upper(), session.upper())}

    def test_a_session_stored_under_its_old_id_matches_its_survivor(self):
        old, survivor, trace = _id(), _id(), _id()

        pairs, reader = self._ask(
            {trace: _unit(survivor)}, {old: survivor}, [trace], [old]
        )

        assert pairs == {(trace, old)}
        reader.remap_groups.assert_called_once_with("trace_session_id_remap", [old])

    @pytest.mark.parametrize("empty", ["traces", "sessions"])
    def test_nothing_is_read_without_both(self, empty):
        trace_ids = [] if empty == "traces" else [_id()]
        session_ids = [] if empty == "sessions" else [_id()]

        pairs, reader = self._ask({}, {}, trace_ids, session_ids)

        assert pairs == set()
        reader.trace_units.assert_not_called()

    def test_pairing_batches_are_project_scoped(self):
        ids = [_id() for _ in range(2001)]
        _, reader = self._ask({}, {}, ids, [_id()])
        assert [call.args[0] for call in reader.trace_units.call_args_list] == [
            ids[:2000],
            ids[2000:],
        ]
        assert all(
            call.kwargs == {"project_id": "p"}
            for call in reader.trace_units.call_args_list
        )
