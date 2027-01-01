"""What Topics keeps of a unit besides its reading (CONTRACT §2.2.12):
scalar root-span attributes with the system dims first, at most 64 keys,
annotations; the unit's numbers; and its evals, rolled up per session.
ClickHouse is replaced by fakes."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2.adapter import split_attributes
from tracer.services.clickhouse.v2.span_reader import SpanUsage
from tracer.services.topics import change_dimensions, unit_data

ID_KEY = change_dimensions.PROMPT_VERSION_ID
TEMPLATE_KEY = change_dimensions.PROMPT_TEMPLATE
T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
WINDOW = (T0 - timedelta(days=1), T0 + timedelta(days=1))


def span(trace_id, session_id=None, *, minutes=0, **fields):
    defaults = {
        "trace_id": trace_id,
        "trace_session_id": session_id,
        "start_time": T0 + timedelta(minutes=minutes),
        "end_time": T0 + timedelta(minutes=minutes, seconds=30),
        "latency_ms": 1000,
        "cost": 0.01,
        "total_tokens": 100,
        "status": "OK",
        "model": "gpt-x",
        "provider": "openai",
        "end_user_id": None,
        "resource_attrs": "{}",
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
        "llm_response_model": "",
        "llm_request_model": "",
    }
    return SimpleNamespace(**{**defaults, **fields})


class FakeReader:
    def __init__(self, spans):
        self.spans = spans
        self.calls = []
        # {unit id: SpanUsage}; None: the read fails.
        self.usage = {}
        self.usage_calls = []

    def usage_by_session_ids(self, ids, *, project_id, since=None, deadline=None):
        self.usage_calls.append(("sessions", list(ids), project_id))
        self.usage_since = since
        if self.usage is None:
            raise RuntimeError("ClickHouse is away")
        return {i: self.usage[i] for i in ids if i in self.usage}

    def usage_by_trace_ids(self, ids, *, project_id, since=None, deadline=None):
        self.usage_calls.append(("traces", list(ids), project_id))
        return {i: self.usage[i] for i in ids if i in self.usage}

    def roots_by_session_ids(self, ids, *, project_id):
        self.calls.append(("sessions", list(ids), project_id))
        return [s for s in self.spans if s.trace_session_id in ids]

    def roots_by_trace_ids(self, ids, *, project_id):
        self.calls.append(("traces", list(ids), project_id))
        return [s for s in self.spans if s.trace_id in ids]


@pytest.fixture
def reader(monkeypatch):
    holder = {}

    @contextmanager
    def get_reader():
        yield holder["reader"]

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", get_reader)
    monkeypatch.setattr(
        unit_data, "_user_labels", lambda ids: {i: f"user-{i}" for i in ids if i}
    )
    monkeypatch.setattr(unit_data, "_annotations", lambda pid, unit, ids: {})

    def use(spans):
        holder["reader"] = FakeReader(spans)
        return holder["reader"]

    return use


def test_attrs_keep_scalars_and_system_dims_from_the_last_root(reader):
    session = str(uuid.uuid4())
    linked = str(uuid.uuid4())
    reader(
        [
            span("t1", session, minutes=0, attrs_string={"plan": "free"}),
            span(
                "t2",
                session,
                minutes=5,
                end_user_id="u9",
                attrs_string={
                    "plan": "business",
                    "prompt.version": "v2.4",
                    "deployment.environment": "production",
                    "input.value": "the user's words",
                    "llm.output_messages.0": "the agent's words",
                    "prompt_template": "Raw",
                    ID_KEY: "forged",
                },
                attrs_number={"retries": 2.0, "score": 0.5},
                attrs_bool={"vip": 1},
                resource_attrs='{"service.version": "1.8.0"}',
                prompt_version_id=linked,
            ),
        ]
    )
    found = unit_data.attrs_for_units("p1", "sessions", [session], WINDOW)
    attrs = found[session]
    assert attrs["plan"] == "business"
    assert attrs["retries"] == 2 and attrs["score"] == 0.5 and attrs["vip"] is True
    assert attrs["model"] == "gpt-x" and attrs["provider"] == "openai"
    assert attrs["prompt_version"] == "v2.4"
    assert attrs[ID_KEY] == linked
    # A customer's own attribute of a plain name is kept as before.
    assert attrs["prompt_template"] == "Raw"
    assert attrs["service_version"] == "1.8.0"
    assert attrs["environment"] == "production"
    assert attrs["user_id"] == "user-u9"
    assert "input.value" not in attrs and "llm.output_messages.0" not in attrs
    assert list(attrs)[:2] == ["model", "provider"]


def test_openinference_prompt_template_version_is_the_prompt_version(reader):
    # The root's maps are what the adapter split stores for an OpenInference span.
    strings, numbers, bools, _ = split_attributes(
        {
            "llm.prompt_template.version": "v3",
            "llm.prompt_template.template": "Answer {question}",
            "plan": "free",
        }
    )
    reader(
        [
            span(
                "t1",
                "s1",
                attrs_string=strings,
                attrs_number=numbers,
                attrs_bool=bools,
            )
        ]
    )
    attrs = unit_data.attrs_for_units("p1", "sessions", ["s1"], WINDOW)["s1"]
    assert attrs["prompt_version"] == "v3"
    assert attrs["plan"] == "free"


def test_attrs_are_capped_at_64_keys_with_system_dims_first(reader):
    many = {f"k{i:03d}": str(i) for i in range(100)}
    linked = str(uuid.uuid4())
    reader(
        [
            span(
                "t1",
                "s1",
                attrs_string={**many, "prompt.version": "v2"},
                prompt_version_id=linked,
            )
        ]
    )
    attrs = unit_data.attrs_for_units("p1", "sessions", ["s1"], WINDOW)["s1"]
    assert len(attrs) == unit_data.MAX_ATTRS
    assert list(attrs)[:2] == ["model", "provider"]
    assert "k000" in attrs and "k099" not in attrs
    # The version the root linked is kept next to its name, cap or not.
    assert attrs["prompt_version"] == "v2"
    assert attrs[ID_KEY] == linked


def test_a_root_never_linked_keeps_no_internal_prompt_key_of_its_own(reader):
    reader(
        [
            span(
                "t1",
                "s1",
                attrs_string={
                    "prompt.version": "v2.4",
                    "prompt_version_id": "v2.4",
                    "prompt_template": "Raw",
                    ID_KEY: "v2.4",
                    TEMPLATE_KEY: "Support",
                },
            )
        ]
    )
    attrs = unit_data.attrs_for_units("p1", "sessions", ["s1"], WINDOW)["s1"]
    assert attrs["prompt_version"] == "v2.4"
    # Only a span's link or its template name fills the internal keys; the
    # customer's attributes of the plain names are kept as they were.
    assert ID_KEY not in attrs and TEMPLATE_KEY not in attrs
    assert attrs["prompt_version_id"] == "v2.4"
    assert attrs["prompt_template"] == "Raw"


def test_annotations_join_the_attrs(reader, monkeypatch):
    reader([span("t1", "s1")])
    monkeypatch.setattr(
        unit_data,
        "_annotations",
        lambda pid, unit, ids: {"s1": {"annotation.Thumbs": "down"}},
    )
    attrs = unit_data.attrs_for_units("p1", "sessions", ["s1"], WINDOW)["s1"]
    assert attrs["annotation.Thumbs"] == "down"


def test_trace_units_name_their_session(reader):
    session = str(uuid.uuid4())
    reader([span("tr1", session), span("tr2", None)])
    found = unit_data.attrs_for_units("p1", "traces", ["tr1", "tr2"], WINDOW)
    assert found["tr1"]["session_id"] == session
    assert found["tr2"]["session_id"] == ""


def _in_postgres(project):
    """A live session with two traces, one of them deleted, and a trace whose
    session was deleted."""
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession

    session = TraceSession.objects.create(project=project)
    ended = TraceSession.objects.create(project=project, deleted=True)
    return SimpleNamespace(
        session=str(session.pk),
        ended=str(ended.pk),
        left=str(Trace.objects.create(project=project, session=session).pk),
        gone=str(
            Trace.objects.create(project=project, session=session, deleted=True).pk
        ),
        last=str(Trace.objects.create(project=project, session=ended).pk),
    )


@pytest.mark.django_db
def test_no_unit_is_read_from_a_deleted_trace_clickhouse_still_holds(
    observe_project, reader, monkeypatch
):
    monkeypatch.setattr(
        "tracer.services.analysis_retention._session_aliases",
        lambda ids: {value: value for value in ids},
    )
    monkeypatch.setattr(unit_data, "project_eval_config_ids", lambda pid: ["e1"])
    asked = []

    def eval_rows(trace_ids, config_ids, window, deadline):
        asked.extend(trace_ids)
        return []

    monkeypatch.setattr(unit_data, "_eval_rows", eval_rows)
    of = _in_postgres(observe_project)
    fake = reader(
        [
            span(of.left, of.session, attrs_string={"channel": "chat"}),
            span(of.gone, of.session, minutes=5, attrs_string={"channel": "phone"}),
            span(of.last, of.ended),
        ]
    )
    # Read whole, the session still counts the deleted trace's spans.
    fake.usage = {
        of.session: SpanUsage(cost=0.05, tokens=300, failed_traces=1),
        of.left: SpanUsage(cost=0.01, tokens=100, failed_traces=0),
    }
    project_id = str(observe_project.pk)

    of_sessions = (project_id, "sessions", [of.session, of.ended], WINDOW)
    metrics = unit_data.metrics_for_units(*of_sessions)
    assert set(metrics) == {of.session}
    held = metrics[of.session]
    assert (held["traces"], held["tokens"]) == (1, 100)
    assert (held["cost_usd"], held["error_count"]) == (0.01, 0)
    assert fake.usage_calls == [("traces", [of.left], project_id)]
    attrs = unit_data.attrs_for_units(*of_sessions)
    assert set(attrs) == {of.session}
    assert attrs[of.session]["channel"] == "chat"
    unit_data.evals_for_units(*of_sessions)
    assert asked == [of.left]

    of_traces = (project_id, "traces", [of.left, of.gone, of.last], WINDOW)
    assert set(unit_data.metrics_for_units(*of_traces)) == {of.left}
    assert set(unit_data.attrs_for_units(*of_traces)) == {of.left}
    asked.clear()
    unit_data.evals_for_units(*of_traces)
    assert of.left in asked
    assert of.gone not in asked


@pytest.mark.django_db
@pytest.mark.parametrize(
    "read", ["metrics_for_units", "attrs_for_units", "evals_for_units"]
)
def test_units_are_not_read_while_what_was_deleted_cannot_be_told(
    observe_project, reader, monkeypatch, read
):
    """Which ids a deleted session was merged with is asked of ClickHouse.
    With no answer the read fails, and a sort never takes that for a unit
    with no data: it stops, to be tried again."""
    from tracer.services import analysis_retention

    def down(ids):
        raise RuntimeError("no answer")

    monkeypatch.setattr(analysis_retention, "_session_aliases", down)
    monkeypatch.setattr(unit_data, "project_eval_config_ids", lambda pid: ["e1"])
    of = _in_postgres(observe_project)
    reader([span(of.left, of.session)])
    units = (str(observe_project.pk), "sessions", [of.session], WINDOW)

    with pytest.raises(analysis_retention.AnalysisSourceExpired):
        getattr(unit_data, read)(*units)

    drain = pytest.importorskip("ee.agenthub.topics.drain")
    attribute_lens = pytest.importorskip("ee.agenthub.topics.attribute_lens")
    enable = pytest.importorskip("tfc.temporal.topics.enable")
    for reading in (drain._unit_data, enable._unit_data, attribute_lens.stored_attrs):
        with pytest.raises(analysis_retention.AnalysisSourceExpired):
            reading(*units)


def test_long_strings_are_not_kept():
    attrs = unit_data.scalar_attrs(
        span("t1", attrs_string={"short": "ok", "long": "x" * 300})
    )
    assert attrs == {"short": "ok"}


RECORDING = "https://recordings.example.test/call.wav"


@pytest.mark.parametrize(
    "key",
    [
        "conversation.recording.mono.combined",
        "conversation.recording.stereo",
        "recording_url",
        "stereo_recording_url",
        "voice_recording_customer_url",
        "gen_ai.voice.recording.url",
        "gen_ai.voice.recording.stereo_url",
        "recordingUrl",
        "audio_url",
        "recording",
    ],
)
@pytest.mark.parametrize("value", [RECORDING, "call-recordings/p/vapi/c/mono.wav"])
def test_a_recording_link_is_never_kept(key, value):
    # A storage key has no scheme: the attribute's key/path shape says what it is.
    attrs = unit_data.scalar_attrs(
        span("t1", attrs_string={key: value, "plan": "business"})
    )
    assert attrs == {"plan": "business"}


def test_a_recording_link_is_not_kept_under_another_key():
    # The recording's own entry is too long to keep; its short copies are not.
    signed = f"{RECORDING}?signature={'s' * 300}"
    attrs = unit_data.scalar_attrs(
        span(
            "t1",
            attrs_string={
                "conversation.recording.stereo": signed,
                "gen_ai.audio.link": RECORDING,
                "note": f"listen at {RECORDING} first",
                "recording": RECORDING,
                "docs": "https://docs.example.test/refunds",
            },
        )
    )
    assert "recordings.example.test" not in json.dumps(attrs)
    assert set(attrs) == {"note", "docs"}
    assert attrs["docs"] == "https://docs.example.test/refunds"


def test_recording_attributes_that_hold_no_link_are_kept():
    attrs = unit_data.scalar_attrs(
        span(
            "t1",
            attrs_string={
                "recording_enabled": "true",
                "recording_disclosed": "yes",
                "conversation.recording.enabled": "true",
            },
            attrs_number={"recording_duration_ms": 1200.0},
            attrs_bool={"recording_available": True},
        )
    )
    assert attrs == {
        "recording_enabled": "true",
        "recording_disclosed": "yes",
        "conversation.recording.enabled": "true",
        "recording_duration_ms": 1200,
        "recording_available": True,
    }


def test_no_recording_link_reaches_a_units_attrs(reader):
    reader(
        [span("t1", "s1", attrs_string={"recording_url": RECORDING, "plan": "free"})]
    )
    attrs = unit_data.attrs_for_units("p1", "sessions", ["s1"], WINDOW)["s1"]
    assert attrs["plan"] == "free"
    assert "recording_url" not in attrs
    assert RECORDING not in json.dumps(attrs)


def test_skill_file_read_evidence_is_never_kept():
    skill = {
        "name": "pdf-tools",
        "files_read": {"path": "/srv/skills/pdf-tools/forms.md"},
    }
    attrs = unit_data.scalar_attrs(
        span(
            "t1",
            attrs_string={
                "plan": "business",
                "fi.skill.files_read.path": "/srv/skills/pdf-tools/SKILL.md",
                "fi.skill": json.dumps(skill),
                # A container with no evidence in it is not kept either.
                "fi": json.dumps({"skill": {"name": "pdf-tools"}}),
            },
            attrs_number={"retries": 1.0, "fi.skill.files_read.dropped_count": 2.0},
            attrs_bool={"vip": True, "fi.skill.files_read.used": True},
        )
    )
    # No key whose values are never read back is kept, counts included;
    # ordinary keys are kept with their types.
    assert attrs == {"plan": "business", "retries": 1, "vip": True}
    assert type(attrs["retries"]) is int
    assert attrs["vip"] is True
    assert "/srv/skills" not in json.dumps(attrs)


def test_a_span_attribute_named_eval_attributes_is_an_ordinary_value():
    def kept(**maps):
        return unit_data.scalar_attrs(span("t1", **maps))

    assert kept(attrs_string={"eval_attributes": "strict"}) == {
        "eval_attributes": "strict"
    }
    numbers = kept(attrs_number={"eval_attributes": 3.0})
    assert numbers == {"eval_attributes": 3}
    assert type(numbers["eval_attributes"]) is int
    assert kept(attrs_bool={"eval_attributes": False}) == {"eval_attributes": False}
    # Text that holds evidence and reads empty without it is not kept.
    cut_short = '{"fi.skill.files_read.path": "/srv/skills/pdf-tools/SKILL.md'
    assert kept(attrs_string={"eval_attributes": cut_short}) == {}


def test_metrics_of_a_session(reader):
    fake = reader(
        [
            span("t1", "s1", minutes=0, latency_ms=800),
            span("t2", "s1", minutes=10, latency_ms=1200, status="ERROR"),
        ]
    )
    fake.usage = {"s1": SpanUsage(cost=0.04, tokens=200, failed_traces=1)}
    metrics = unit_data.metrics_for_units("p1", "sessions", ["s1"], WINDOW)["s1"]
    assert metrics["cost_usd"] == pytest.approx(0.04)
    assert metrics["latency_ms"] == 1000
    assert metrics["tokens"] == 200
    assert metrics["error_count"] == 1
    assert metrics["traces"] == 2 and metrics["turns"] == 2
    assert metrics["duration_ms"] == pytest.approx((10 * 60 + 30) * 1000)
    assert metrics["started_at"] == T0.isoformat()
    assert metrics["last_started_at"] == (T0 + timedelta(minutes=10)).isoformat()
    assert (
        metrics["last_seen_at"] == (T0 + timedelta(minutes=10, seconds=30)).isoformat()
    )


def test_a_units_times_carry_their_zone(reader):
    """The spans' reader gives UTC times without a zone."""
    start = T0.replace(tzinfo=None)
    reader([span("t1", "s1", start_time=start, end_time=start + timedelta(minutes=2))])
    metrics = unit_data.metrics_for_units("p1", "sessions", ["s1"], WINDOW)["s1"]
    assert metrics["started_at"] == metrics["last_started_at"] == T0.isoformat()
    assert metrics["last_seen_at"] == (T0 + timedelta(minutes=2)).isoformat()


def test_what_a_unit_cost_is_of_all_its_spans(reader):
    """A model call's usage is on its own span as often as on the root: the
    roots' amounts are never what a unit cost."""
    fake = reader([span("t1", "s1", cost=0, total_tokens=0), span("t2", "s2", cost=9)])
    fake.usage = {
        "s1": SpanUsage(cost=0.0212345678, tokens=1930, failed_traces=0),
        "s2": SpanUsage(cost=None, tokens=40, failed_traces=0),
    }
    found = unit_data.metrics_for_units("p1", "sessions", ["s1", "s2"], WINDOW)
    assert fake.usage_calls == [("sessions", ["s1", "s2"], "p1")]
    # No day long before the first of them is read for them.
    assert fake.usage_since == T0 - timedelta(days=1)
    assert found["s1"]["cost_usd"] == 0.021235 and found["s1"]["tokens"] == 1930
    # A price nobody knows is not a price of zero.
    assert found["s2"]["cost_usd"] is None and found["s2"]["tokens"] == 40
    assert found["s1"][unit_data.USAGE_OF] == unit_data.ALL_SPANS


@pytest.mark.parametrize("usage", [None, {}], ids=["failed", "no-row"])
def test_a_usage_that_cannot_be_read_is_unknown_not_free(reader, usage):
    fake = reader([span("t1", "s1", cost=0.01, latency_ms=700)])
    fake.usage = usage
    metrics = unit_data.metrics_for_units("p1", "sessions", ["s1"], WINDOW)["s1"]
    assert metrics["cost_usd"] is None and metrics["tokens"] is None
    assert metrics["latency_ms"] == 700 and metrics["turns"] == 1
    # Left unmarked, so it is read again.
    assert unit_data.USAGE_OF not in metrics


def test_metrics_of_a_trace_count_one_turn(reader):
    reader([span("tr1", "s1")])
    assert (
        unit_data.metrics_for_units("p1", "traces", ["tr1"], WINDOW)["tr1"]["turns"]
        == 1
    )


def test_reads_are_batched_by_500(reader, monkeypatch):
    fake = reader([])
    unit_data.metrics_for_units(
        "p1", "sessions", [f"s{i}" for i in range(1200)], WINDOW
    )
    assert [len(call[1]) for call in fake.calls] == [500, 500, 200]
    assert all(call[2] == "p1" for call in fake.calls)


def test_the_deadline_stops_further_batches(reader, monkeypatch):
    fake = reader([])
    monkeypatch.setattr(unit_data, "_expired", lambda deadline: True)
    assert unit_data.metrics_for_units("p1", "sessions", ["s1"], WINDOW) == {}
    assert fake.calls == []


def test_evals_roll_up_per_session(reader, monkeypatch):
    reader([span("t1", "s1"), span("t2", "s1"), span("t3", "s2")])
    monkeypatch.setattr(unit_data, "project_eval_config_ids", lambda pid: ["e1", "e2"])
    rows = [
        {
            "trace_id": "t1",
            "config_id": "e1",
            "passed": 1,
            "score": 0.8,
            "label": "good",
        },
        {
            "trace_id": "t2",
            "config_id": "e1",
            "passed": 0,
            "score": 0.4,
            "label": "good",
        },
        {
            "trace_id": "t1",
            "config_id": "e2",
            "passed": None,
            "score": None,
            "label": "calm",
        },
        {"trace_id": "t3", "config_id": "e1", "passed": 1, "score": 1.0, "label": None},
    ]
    sent = {}

    def eval_rows(trace_ids, config_ids, window, deadline):
        sent["traces"] = sorted(trace_ids)
        sent["configs"] = config_ids
        return rows

    monkeypatch.setattr(unit_data, "_eval_rows", eval_rows)
    found = unit_data.evals_for_units("p1", "sessions", ["s1", "s2"], WINDOW)
    assert sent == {"traces": ["t1", "t2", "t3"], "configs": ["e1", "e2"]}
    assert found["s1"]["e1"] == {
        "passed": False,
        "score": pytest.approx(0.6),
        "label": "good",
    }
    assert found["s1"]["e2"] == {"passed": None, "score": None, "label": "calm"}
    assert found["s2"]["e1"] == {"passed": True, "score": 1.0, "label": None}


def test_evals_of_traces_are_read_as_they_are(monkeypatch):
    monkeypatch.setattr(unit_data, "project_eval_config_ids", lambda pid: ["e1"])
    monkeypatch.setattr(
        unit_data,
        "_eval_rows",
        lambda ids, configs, window, deadline: [
            {
                "trace_id": "tr1",
                "config_id": "e1",
                "passed": 1,
                "score": 0.9,
                "label": "ok",
            }
        ],
    )
    assert unit_data.evals_for_units("p1", "traces", ["tr1"], WINDOW) == {
        "tr1": {"e1": {"passed": True, "score": 0.9, "label": "ok"}}
    }


@pytest.fixture
def eval_reads(monkeypatch):
    """The statements ``_eval_rows`` sends, as (sql, params, options)."""
    from tracer.services.clickhouse.v2 import query_service

    sent = []

    class Service:
        def execute_ch_query(self, sql, params, **options):
            sent.append((sql, params, options))
            return SimpleNamespace(data=[])

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    return sent


@pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_evals_are_read_by_their_newest_version(eval_reads, settings, table):
    settings.CH25_EVAL_LOGGER_TABLE = table
    trace, config = str(uuid.uuid4()), str(uuid.uuid4())
    ist = timezone(timedelta(hours=5, minutes=30))
    window = (WINDOW[0].astimezone(ist), WINDOW[1].astimezone(ist))
    unit_data._eval_rows([trace], [config], window, unit_data._deadline())

    [(sql, params, options)] = eval_reads
    inner, outer = sql.split("LIMIT 1 BY id")
    # Live and completed are asked of the newest version only.
    version = "_version" if table.endswith("_v2") else "_peerdb_version"
    assert f"ORDER BY {version} DESC" in inner
    assert "WHERE" not in inner.replace("PREWHERE", "")
    assert "WHERE row_live AND row_completed" in outer
    assert ("_peerdb_is_deleted = 0" in inner) is (table == "tracer_eval_logger")
    # The ids reach the sort key as they are stored.
    assert "toString(trace_id) IN" not in sql
    assert params["tu_ids"] == (trace,) and params["tu_configs"] == (config,)
    # The window is two instants, whatever zone it came in.
    assert params["tu_start_us"] == int(WINDOW[0].timestamp()) * 1_000_000
    assert params["tu_end_us"] == int(WINDOW[1].timestamp()) * 1_000_000
    # The unit read's own deadline stops the statement on the server.
    assert 0 < options["server_execution_cap_ms"] <= unit_data.DEADLINE_MS


def test_trace_ids_that_are_not_uuids_have_no_evals_to_read(eval_reads):
    trace, config = str(uuid.uuid4()), str(uuid.uuid4())
    deadline = unit_data._deadline()
    assert unit_data._eval_rows(["tr-1"], [config], WINDOW, deadline) == []
    assert eval_reads == []
    unit_data._eval_rows(["tr-1", trace], [config], None, deadline)
    [(sql, params, _)] = eval_reads
    assert params == {"tu_ids": (trace,), "tu_configs": (config,)}
    assert "created_at >=" not in sql


def test_no_eval_configs_no_read(monkeypatch):
    monkeypatch.setattr(unit_data, "project_eval_config_ids", lambda pid: [])
    called = []
    monkeypatch.setattr(
        unit_data, "_eval_rows", lambda *args: called.append(args) or []
    )
    assert unit_data.evals_for_units("p1", "traces", ["tr1"], WINDOW) == {}
    assert called == []


def test_rollup():
    assert unit_data.rollup([{"passed": True}, {"passed": True}])["passed"] is True
    assert unit_data.rollup([{"passed": True}, {"passed": None}])["passed"] is None
    assert (
        unit_data.rollup([{"label": "a"}, {"label": "b"}, {"label": "b"}])["label"]
        == "b"
    )
