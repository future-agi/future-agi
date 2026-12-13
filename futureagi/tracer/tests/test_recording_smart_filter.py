"""What the smart filter's value grounding hands the model where recording URLs
are withheld.

The smart filter (``POST /model-hub/ai-filter/`` in ``smart`` mode) grounds a
custom attribute in the stored values of the request's project: the model asks
for the values that match a search, and the value read
(``AttributeReadSelector.read_values``, in the request's organization) serves a
value that holds a URL only where the recording verdict of its trace keeps it,
as the trace-wide evidence read decides it. These tests send the real request
through the real view, value read and evidence read, over spans seeded in
ClickHouse. Only the model's tool loop (``_run_smart_agent``) is stood in for:
the stand-in asks for each field's values, as the model does, and records what
it is handed. (The test of fields asked in separate turns runs the real loop
with a stubbed model.)

The value read is a sample by design wherever it serves a typed value beside
the JSON overflow lane, or reads that lane over more spans than one candidate
page of it, so the complete fixtures keep their URLs in JSON lists on a few
spans:

- in an organization with a call whose run keeps no recordings, no URL of a
  trace linked to that call is handed to the model, while the URL of a trace
  linked to a call whose run keeps them is;
- where the organization is unknown, a trace whose only evidence is a provider
  call id is served in strict mode: none of its URLs is handed to the model,
  under a recording-named key or not, while a trace with no evidence keeps its
  URL; in the organization itself, where that id names no call, the trace
  keeps every URL. The view reads the organization of the request's
  workspace, so the unknown case calls the real value fetch with none;
- where the evidence read fails, no verdict is reached: the grounding is
  unavailable (503) and nothing is handed to the model;
- the fields of one request share one memo of the recording check, so two
  fields over the same traces send one evidence statement, and a failed read is
  not kept as a verdict for the next field;
- the fields the model asks for together, in one turn, have their evidence read
  once, for the union of their traces, before any of them is read for its
  values (``ai_filter._read_union_recording_evidence``): two fields over
  different traces send one evidence statement, and where that read fails the
  request is unavailable and keeps no evidence. The union is the lookups of
  one turn: fields the model asks for in separate turns read their evidence
  separately, one statement per turn for the traces the memo does not hold, and
  a statement that fails keeps no evidence. The union's page budget is judged
  over every field's traces together: where they exceed it, the largest trace
  is set aside in strict mode and withheld, though each field's traces fit it
  on their own;
- the evidence read of a value runs in the request wall, less a reserve, not
  in the value read wall: one that outlasts the value read wall but fits what
  the request wall leaves still reaches its verdict, and one that does not fit
  it is unavailable. The value read's own statements keep the value read wall.

A value read that is a sample is refused as too broad (422) by design: on the
large-trace fixture, whose URL is a typed value beside the JSON overflow lane
on a trace of 1,500 spans, the grounding is refused whether the trace keeps
its URLs or not, and nothing is handed to the model.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.cache import cache
from rest_framework import status

from model_hub.views import ai_filter
from tracer.services import simulation_recordings
from tracer.services.clickhouse.attribute_reads import (
    AttributeReadSelector,
    AttributeValueRead,
)
from tracer.services.clickhouse.v2.query_service import reset_v2_query_client
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.test_attribute_read_recording_check_budget import (
    OffsetClock,
    use_clock,
)
from tracer.tests.test_recording_failure_paths import install_faults, store_error
from tracer.tests.test_recording_large_traces import Shape, _Large
from tracer.tests.test_simulation_call_recordings import (
    OTHER_KEY,
    PROVIDER_RAW_LOGS,
    linked_call,
)
from tracer.tests.test_simulation_call_recordings_lists import _Seeded

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

# Recording URLs held under a key that names a recording, and ordinary links
# held under one that does not, each as a JSON list: no span holds either key
# as a typed value, so a value read of a few spans is complete.
RECORDINGS_KEY = "conversation.recording.urls"
LINKS_KEY = "support.links"
# The search the stand-in model grounds every field with: every URL seeded
# here matches it.
SEARCH = "example.test"
# The real tool loop, kept here because the ``grounding`` fixture replaces it
# with a stand-in; a test that drives the loop itself puts it back.
RUN_SMART_AGENT = ai_filter._run_smart_agent


def recording_url(label: str) -> str:
    return f"https://recordings.example.test/{label}-{uuid.uuid4().hex[:8]}.wav"


def link_url(label: str) -> str:
    return f"https://docs.example.test/{label}-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def seeded(observe_project):
    yield _Seeded(observe_project)
    cache.clear()


def seed_trace(
    seeded: _Seeded,
    name: str,
    attributes: dict[str, Any],
    call_id: Any = None,
    *,
    children: int = 0,
) -> str:
    """Seed a recent trace named ``name``: a root span holding ``attributes``
    and, where ``call_id`` is given, a child span that links that call, then
    ``children`` more child spans that hold nothing. Returns the trace id."""
    started = datetime.now(UTC) - timedelta(minutes=3)
    trace_id = str(uuid.uuid4())
    root = seeded._span(trace_id, None, "conversation", attributes, started)
    spans = [root]
    if call_id is not None:
        link = {SIMULATION_MARK_KEY: str(call_id)}
        spans.append(seeded._span(trace_id, root["id"], "tts", link, started))
    spans.extend(
        seeded._span(trace_id, root["id"], "llm", {}, started) for _ in range(children)
    )
    seed_ch_spans(spans)
    cache.clear()
    seeded.trace_ids[name] = trace_id
    return trace_id


def seed_kept_and_withheld(
    seeded: _Seeded, organization: Any, workspace: Any
) -> tuple[str, str]:
    """Two traces holding a recording URL under ``RECORDINGS_KEY``: one linked
    to a call whose run keeps no recordings, one linked to a call whose run
    keeps them. Returns their URLs, withheld and kept."""
    withheld_call = linked_call(organization, workspace, "traces")
    kept_call = linked_call(organization, workspace, "full")
    withheld, kept = recording_url("withheld"), recording_url("kept")
    seed_trace(
        seeded,
        "withheld",
        {RECORDINGS_KEY: [withheld]},
        call_id=withheld_call.id,
    )
    seed_trace(seeded, "kept", {RECORDINGS_KEY: [kept]}, call_id=kept_call.id)
    return withheld, kept


def attribute_field(key: str) -> dict[str, Any]:
    """The smart filter schema row of the custom attribute ``key``."""
    return {
        "field": key,
        "property_id": f"custom_attribute:{key}",
        "label": key,
        "type": "string",
        "category": "attribute",
    }


def evidence_reads(faults: Any) -> list[set[str]]:
    """The traces each evidence statement (not the size probe) sent through
    ``faults`` listed, in the order sent."""
    return [set(traces) for kind, traces in faults.sent if kind == "evidence"]


def evidence_entries(memo: dict[Any, Any]) -> list[Any]:
    """The keys of ``memo`` that hold the evidence of a trace."""
    return [
        key for key in memo if isinstance(key, tuple) and key[:1] == ("trace_evidence",)
    ]


def record_request_memos(monkeypatch: pytest.MonkeyPatch) -> list[dict[Any, Any]]:
    """Record the recording memo of the requests the smart filter serves, as the
    view asks for it, in order."""
    memos: list[dict[Any, Any]] = []
    request_memo = simulation_recordings.request_recording_memo

    def recorded_memo(request: Any) -> dict[Any, Any]:
        memo = request_memo(request)
        memos.append(memo)
        return memo

    monkeypatch.setattr(simulation_recordings, "request_recording_memo", recorded_memo)
    return memos


def lookup_call(property_id: str) -> Any:
    """The model's ``get_field_values`` tool call for ``property_id``, searched
    with ``SEARCH``."""
    return SimpleNamespace(
        id=f"lookup-{property_id}",
        function=SimpleNamespace(
            name="get_field_values",
            arguments=json.dumps({"field_id": property_id, "search_query": SEARCH}),
        ),
    )


# The stand-in below is one model turn that asks for every schema field, and it
# calls ``prepare`` of the fetcher only where the real view does:
#
# - ``_run_smart_agent`` prepares the lookups of a turn only when its
#   ``fetch_values`` is a ``_ValueFetcher`` (the view builds one for the
#   sources ``traces`` and ``sessions``, from ``prepare_trace_values``) and
#   ``_turn_value_requests`` returns more than one ``(field_id, search_query)``
#   pair for the turn's tool calls;
# - ``_turn_value_requests`` keeps a ``get_field_values`` call only for a field
#   of the schema that is not answered from its configured choices, with a
#   search the agent accepts (``_normalize_grounding_search``), each pair once.
#   The stand-in calls it, so it keeps those rules and no copy of them;
# - the view's ``prepare_values`` then hands the pairs to
#   ``_read_union_recording_evidence``, which is real code here too: it reads
#   only custom attributes, each once, two or more of them, and only with the
#   request's deadline and memo.
#
# A turn that asks for fewer than two such lookups prepares nothing, and fields
# asked in separate turns are prepared separately, never together: the
# integration test of that limit drives the real loop (``ask_in_separate_turns``).
class Grounding:
    """The smart filter's value grounding, as the model is handed it.

    Stands in for the model's tool loop (``ai_filter._run_smart_agent``) with
    one that asks the value tool once for each schema field, with ``SEARCH``,
    all in one turn, prepares that turn's lookups as the loop does (see the
    comment above) and then reads each, records the values handed back
    (``values``, by key, sorted) or the refusal the tool raised
    (``refusals``), and submits no filter. Every value read the tool sends
    for its values is recorded as the real ``read_values`` returns it
    (``reads``); a read that only collects trace keys for the union evidence
    read is not. Each request starts all three afresh.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.values: dict[str, list[str]] = {}
        self.refusals: list[tuple[int, str]] = []
        self.reads: list[AttributeValueRead] = []
        read_values = AttributeReadSelector.read_values

        def recorded(
            selector: AttributeReadSelector, *args: Any, **kwargs: Any
        ) -> AttributeValueRead:
            read = read_values(selector, *args, **kwargs)
            if getattr(selector, "recording_keys_sink", None) is None:
                self.reads.append(read)
            return read

        monkeypatch.setattr(AttributeReadSelector, "read_values", recorded)
        monkeypatch.setattr(ai_filter, "_run_smart_agent", self.run)

    def run(
        self,
        query: str,
        schema: list[dict[str, Any]],
        fetch_values: Callable[..., list[str]],
        *,
        deadline: Any = None,
    ) -> list[dict[str, Any]]:
        schema_by_id = {
            ai_filter._ai_schema_identity(row): row
            for row in schema
            if isinstance(row, dict)
            and row.get("field")
            and ai_filter._ai_schema_identity(row)
        }
        choices = {
            property_id: row["choices"]
            for property_id, row in schema_by_id.items()
            if row.get("choices")
        }
        turn = [lookup_call(property_id) for property_id in schema_by_id]
        # With the union read reverted the view has neither name: the fields
        # are then read one by one, so the tests fail on the statements they
        # count, not here.
        fetcher_class = getattr(ai_filter, "_ValueFetcher", None)
        turn_requests = getattr(ai_filter, "_turn_value_requests", None)
        try:
            if (
                fetcher_class is not None
                and turn_requests is not None
                and isinstance(fetch_values, fetcher_class)
            ):
                asked = turn_requests(turn, schema_by_id, choices)
                if len(asked) > 1:
                    fetch_values.prepare(asked)
            for row in schema:
                property_id = ai_filter._ai_schema_identity(row)
                if property_id in choices:
                    values = choices[property_id]
                else:
                    values = fetch_values(property_id, search_query=SEARCH)
                self.values[row["field"]] = sorted(values)
        except ai_filter.SmartFilterGroundingError as error:
            self.refusals.append((error.status_code, error.code))
            raise
        return []

    def ask(self, client: Any, seeded: _Seeded, *keys: str) -> Any:
        """Ask the smart filter to ground ``keys`` in the project of
        ``seeded``; returns the response."""
        self.values, self.refusals, self.reads = {}, [], []
        return client.post(
            "/model-hub/ai-filter/",
            {
                "mode": "smart",
                "source": "traces",
                "query": "calls whose audio is at this address",
                "project_id": str(seeded.project.id),
                "schema": [attribute_field(key) for key in keys],
            },
            format="json",
        )


@pytest.fixture
def grounding(monkeypatch) -> Grounding:
    return Grounding(monkeypatch)


def assert_complete(grounding: Grounding) -> None:
    """Every value read of the request was complete: the fixture is no sample,
    so what the model was handed is the whole answer."""
    assert grounding.reads
    for read in grounding.reads:
        assert read.metadata.query_complete is True, read.metadata


def read_with_no_organization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the organization the smart filter reads its values in unknown.

    The view hands the value read the organization of the request's
    workspace (``None`` where it has none), not ``request_organization``;
    here the real value fetch is called with ``None``."""
    fetch = ai_filter._fetch_trace_field_values

    def fetch_unknown(*args: Any, **kwargs: Any) -> list[str]:
        kwargs["organization"] = None
        return fetch(*args, **kwargs)

    monkeypatch.setattr(ai_filter, "_fetch_trace_field_values", fetch_unknown)


# --- A call whose run keeps no recordings -------------------------------------------


def test_grounding_leaves_out_the_url_of_a_trace_of_a_no_recording_run(
    auth_client, seeded, organization, workspace, grounding
):
    withheld, kept = seed_kept_and_withheld(seeded, organization, workspace)

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    # Keep twin: the URL of the trace whose run keeps its recordings is handed
    # to the model. No URL of the other trace is.
    assert grounding.values == {RECORDINGS_KEY: [kept]}
    assert withheld not in json.dumps(grounding.values)
    assert grounding.refusals == []


# --- An unknown organization and a provider call id -------------------------------


def test_grounding_in_no_organization_leaves_out_every_url_of_a_trace_with_evidence(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    # A call of the organization, so its value reads run the evidence read.
    linked_call(organization, workspace, "traces")
    recording = recording_url("pulled")
    pulled_link, other_link = link_url("pulled"), link_url("other")
    # A call pulled from a provider: its only evidence is the provider call id
    # of its raw log, which names no call of the organization.
    pulled = {
        RECORDINGS_KEY: [recording],
        LINKS_KEY: [pulled_link],
        "raw_log": json.dumps(PROVIDER_RAW_LOGS["vapi"][0]),
    }
    seed_trace(seeded, "pulled", pulled)
    # A trace with no evidence at all.
    seed_trace(seeded, "other", {LINKS_KEY: [other_link]})
    # The evidence statements are recorded; no fault is set.
    evidence = install_faults(monkeypatch)

    # Keep twin: in the request's organization the provider call id names no
    # call, so the pulled trace keeps every URL.
    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    assert grounding.values == {
        RECORDINGS_KEY: [recording],
        LINKS_KEY: sorted([pulled_link, other_link]),
    }
    assert {kind for kind, _ in evidence.sent} == {"probe", "evidence"}
    # One evidence statement for both fields, over the traces of both: the
    # recording key reads the pulled trace, the links key that and the other.
    # Fails where each field reads its own (two statements, the second of
    # them over the other trace).
    both = {seeded.trace_ids["pulled"], seeded.trace_ids["other"]}
    assert evidence_reads(evidence) == [both]

    read_with_no_organization(monkeypatch)
    evidence.sent.clear()
    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    # No call can be checked: the pulled trace is served in strict mode, so
    # none of its URLs is handed to the model, the recording nor the ordinary
    # link. The trace with no evidence keeps its link.
    assert grounding.values == {RECORDINGS_KEY: [], LINKS_KEY: [other_link]}
    assert {kind for kind, _ in evidence.sent} == {"probe", "evidence"}
    assert evidence_reads(evidence) == [both]


# --- An evidence read that fails ----------------------------------------------------


def evidence_unavailable() -> Exception:
    return simulation_recordings.TraceEvidenceUnavailable("evidence unavailable")


# The failures of the evidence read: its own, and a ClickHouse error that is
# no per-query cap.
EVIDENCE_FAILURES: dict[str, Callable[[], Exception]] = {
    "unavailable": evidence_unavailable,
    "clickhouse": store_error,
}


@pytest.mark.parametrize("failure", list(EVIDENCE_FAILURES))
def test_grounding_is_unavailable_where_the_evidence_read_fails(
    auth_client, seeded, organization, workspace, grounding, monkeypatch, failure
):
    withheld, kept = seed_kept_and_withheld(seeded, organization, workspace)
    faults = install_faults(monkeypatch)

    # Keep twin: with no fault the kept URL is handed to the model.
    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    assert grounding.values == {RECORDINGS_KEY: [kept]}
    assert {kind for kind, _ in faults.sent} == {"probe", "evidence"}

    faults.error = EVIDENCE_FAILURES[failure]()
    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY)

    # No verdict is reached: the value read says so, the grounding is
    # unavailable, and no value is handed to the model or answered.
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "ai_filter_grounding_unavailable"
    assert grounding.refusals == [(503, "ai_filter_grounding_unavailable")]
    assert grounding.values == {}
    (read,) = grounding.reads
    assert read.metadata.query_complete is False
    assert read.metadata.query_error_code == "query_failed"
    body = response.content.decode()
    assert "://" not in body
    assert withheld not in body
    assert faults.fired


# --- Two fields over the same traces ------------------------------------------------


def seed_two_key_traces(
    seeded: _Seeded, organization: Any, workspace: Any
) -> tuple[list[str], list[str]]:
    """Two traces, each holding a URL under ``RECORDINGS_KEY`` and one under
    ``LINKS_KEY``: one linked to a call whose run keeps no recordings, one
    linked to a call whose run keeps them. Returns the URLs of the kept trace
    and those of the withheld trace, each as ``[recording, link]``."""
    withheld_call = linked_call(organization, workspace, "traces")
    kept_call = linked_call(organization, workspace, "full")
    kept = [recording_url("kept"), link_url("kept")]
    withheld = [recording_url("withheld"), link_url("withheld")]
    seed_trace(
        seeded,
        "withheld",
        {RECORDINGS_KEY: [withheld[0]], LINKS_KEY: [withheld[1]]},
        call_id=withheld_call.id,
    )
    seed_trace(
        seeded,
        "kept",
        {RECORDINGS_KEY: [kept[0]], LINKS_KEY: [kept[1]]},
        call_id=kept_call.id,
    )
    return kept, withheld


def test_two_fields_over_the_same_traces_read_their_evidence_once(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    # Fails where each field keeps a memo of its own: the evidence statement
    # (the one with ``groupUniqArrayIf``) is then sent once per field, twice.
    kept, withheld = seed_two_key_traces(seeded, organization, workspace)
    faults = install_faults(monkeypatch)

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    assert len(grounding.reads) == 2
    # The same values as with a memo per field: the URLs of the trace whose run
    # keeps its recordings, none of the other trace's.
    assert grounding.values == {RECORDINGS_KEY: [kept[0]], LINKS_KEY: [kept[1]]}
    assert not any(url in json.dumps(grounding.values) for url in withheld)
    assert grounding.refusals == []
    # One evidence statement (and one size probe) for both fields, over both
    # traces: both are answered from the one read made before either field is
    # read for its values.
    evidence = [traces for kind, traces in faults.sent if kind == "evidence"]
    probes = [traces for kind, traces in faults.sent if kind == "probe"]
    both = {seeded.trace_ids["withheld"], seeded.trace_ids["kept"]}
    assert [set(traces) for traces in evidence] == [both]
    assert [set(traces) for traces in probes] == [both]


# --- Two fields over different traces -----------------------------------------------


def seed_different_traces(
    seeded: _Seeded, organization: Any, workspace: Any
) -> tuple[str, str, str]:
    """Three traces, and two keys that name different ones of them:
    ``RECORDINGS_KEY`` is held by a trace linked to a call whose run keeps no
    recordings and by one linked to a call whose run keeps them, ``LINKS_KEY``
    by a third trace linked to the second call only. Returns the recording
    URL of the kept trace, the link of the third, and the recording URL of
    the withheld trace."""
    withheld_call = linked_call(organization, workspace, "traces")
    kept_call = linked_call(organization, workspace, "full")
    withheld, kept = recording_url("withheld"), recording_url("kept")
    third = link_url("third")
    seed_trace(
        seeded, "withheld", {RECORDINGS_KEY: [withheld]}, call_id=withheld_call.id
    )
    seed_trace(seeded, "kept", {RECORDINGS_KEY: [kept]}, call_id=kept_call.id)
    seed_trace(seeded, "third", {LINKS_KEY: [third]}, call_id=kept_call.id)
    return kept, third, withheld


def test_fields_over_different_traces_read_their_evidence_in_one_statement(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    # Fails where each field reads the evidence of its own traces: the first
    # field's statement lists two of the traces, the second field's the third,
    # and the two statements overrun the request wall under load.
    kept, third, withheld = seed_different_traces(seeded, organization, workspace)
    faults = install_faults(monkeypatch)

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    assert len(grounding.reads) == 2
    # The same values as with a read for each field: the kept trace's
    # recording URL, the third trace's link, nothing of the withheld trace.
    assert grounding.values == {RECORDINGS_KEY: [kept], LINKS_KEY: [third]}
    assert withheld not in json.dumps(grounding.values)
    assert grounding.refusals == []
    # One evidence statement (and one size probe) for the traces of both.
    every = {seeded.trace_ids[name] for name in ("withheld", "kept", "third")}
    assert evidence_reads(faults) == [every]
    probes = [set(traces) for kind, traces in faults.sent if kind == "probe"]
    assert probes == [every]


def test_a_failed_union_read_is_unavailable_and_keeps_no_evidence(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    kept, third, withheld = seed_different_traces(seeded, organization, workspace)
    faults = install_faults(monkeypatch)
    memos = record_request_memos(monkeypatch)
    every = {"withheld", "kept", "third"}
    faults.error = evidence_unavailable()

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    # No verdict is reached for the request: unavailable, no value handed to
    # the model (no field was read for its values) or answered.
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "ai_filter_grounding_unavailable"
    assert grounding.refusals == [(503, "ai_filter_grounding_unavailable")]
    assert grounding.values == {}
    assert grounding.reads == []
    body = response.content.decode()
    assert "://" not in body
    assert withheld not in body
    # The one statement that failed was the union's, over every field's traces,
    # and it left no evidence in the request's memo.
    assert [(kind, set(traces)) for kind, traces in faults.fired] == [
        ("evidence", {seeded.trace_ids[name] for name in every})
    ]
    assert memos
    assert evidence_entries(memos[0]) == []

    # A following request has a memo of its own and reads the evidence again.
    faults.error = None
    faults.sent.clear()
    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert grounding.values == {RECORDINGS_KEY: [kept], LINKS_KEY: [third]}
    assert evidence_reads(faults) == [{seeded.trace_ids[name] for name in every}]
    assert memos[-1] is not memos[0]
    assert len(evidence_entries(memos[-1])) == 3


# --- The page budget of the union read ----------------------------------------------


def test_the_union_read_sets_aside_by_the_page_budget_of_every_fields_traces(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    # Fails where each field reads the evidence of its own traces: each field's
    # traces fit the page budget on their own, so the kept trace is read and
    # its recording URL handed to the model.
    withheld_call = linked_call(organization, workspace, "traces")
    kept_call = linked_call(organization, workspace, "full")
    withheld, kept = recording_url("withheld"), recording_url("kept")
    third = link_url("third")
    # Stored rows: two for the withheld trace and the third, three for the kept
    # trace (one more child span). The recording key's traces hold five rows
    # and the links key's two, each within a page budget of five; together
    # they hold seven.
    seed_trace(
        seeded, "withheld", {RECORDINGS_KEY: [withheld]}, call_id=withheld_call.id
    )
    seed_trace(
        seeded,
        "kept",
        {RECORDINGS_KEY: [kept]},
        call_id=kept_call.id,
        children=1,
    )
    seed_trace(seeded, "third", {LINKS_KEY: [third]}, call_id=kept_call.id)
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 5)
    faults = install_faults(monkeypatch)
    memos = record_request_memos(monkeypatch)

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    assert len(grounding.reads) == 2
    assert grounding.refusals == []
    # The page budget is judged over the union's pool: its seven rows do not
    # fit, so the largest trace, the kept one, is set aside in strict mode and
    # none of its URLs is handed to the model. The third keeps its link.
    assert grounding.values == {RECORDINGS_KEY: [], LINKS_KEY: [third]}
    body = json.dumps(grounding.values)
    assert kept not in body
    assert withheld not in body
    # One size probe over every field's traces, then one evidence statement
    # over those that fit, without the kept trace.
    every = {seeded.trace_ids[name] for name in ("withheld", "kept", "third")}
    probes = [set(traces) for kind, traces in faults.sent if kind == "probe"]
    assert probes == [every]
    assert evidence_reads(faults) == [
        {seeded.trace_ids["withheld"], seeded.trace_ids["third"]}
    ]
    # The set-aside is kept in the request's memo only, as the kept trace's
    # entry, so each field's own check finds it there and sends no statement.
    assert memos
    entries = {key[1][1]: memos[-1][key] for key in evidence_entries(memos[-1])}
    assert set(entries) == every
    assert entries[seeded.trace_ids["kept"]] == simulation_recordings.STRICT_PAGE_BUDGET
    assert isinstance(entries[seeded.trace_ids["withheld"]], tuple)
    assert isinstance(entries[seeded.trace_ids["third"]], tuple)


# --- An organization with no run ----------------------------------------------------


def record_collecting_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the attribute each collecting value read (one given
    ``recording_keys_sink``) reads, in order."""
    collected: list[str] = []
    fetch = ai_filter._fetch_trace_field_values

    def recorded(project_ids: Any, metric_name: str, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("recording_keys_sink") is not None:
            collected.append(metric_name)
        return fetch(project_ids, metric_name, *args, **kwargs)

    monkeypatch.setattr(ai_filter, "_fetch_trace_field_values", recorded)
    return collected


def test_fields_in_an_organization_with_no_run_are_not_collected_first(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    # Fails where the fields are collected whatever the organization holds:
    # with no run or hosted job and no value naming a link no check reads
    # evidence, so collecting first would only run each attribute statement
    # twice.
    recording, link = recording_url("plain"), link_url("plain")
    seed_trace(seeded, "plain", {RECORDINGS_KEY: [recording], LINKS_KEY: [link]})
    faults = install_faults(monkeypatch)
    collected = record_collecting_reads(monkeypatch)

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    assert grounding.refusals == []
    # No check reads evidence: every value is served, its URL included.
    assert grounding.values == {RECORDINGS_KEY: [recording], LINKS_KEY: [link]}
    assert collected == []
    assert faults.sent == []

    # Twin, which fails where the collecting is left out for an organization
    # with a run: a check then reads evidence whatever its values name, so both
    # fields are collected first and the evidence of their one trace is read in
    # one statement. The trace links no call, so its values are served as
    # before.
    linked_call(organization, workspace, "full")
    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert grounding.values == {RECORDINGS_KEY: [recording], LINKS_KEY: [link]}
    assert len(collected) == 2
    assert evidence_reads(faults) == [{seeded.trace_ids["plain"]}]


# --- A failed read is not kept as a verdict -----------------------------------------


def test_a_failed_evidence_read_is_not_kept_for_the_next_field(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    # A guard of the shared memo, not a pin of the sharing: it passes with the
    # memo per field too, and fails where a failure is kept as a verdict.
    # The first field's evidence read fails, so its grounding is unavailable.
    # The second field is then asked with the same request memo, after the
    # store has recovered: it reads the evidence itself (were the failure kept
    # as no evidence, it would be handed the withheld trace's URL) and is
    # handed the kept URL only. The request still answers 503.
    kept, withheld = seed_two_key_traces(seeded, organization, workspace)
    faults = install_faults(monkeypatch)
    faults.error = evidence_unavailable()

    def run(
        query: str,
        schema: list[dict[str, Any]],
        fetch_values: Callable[..., list[str]],
        *,
        deadline: Any = None,
    ) -> list[dict[str, Any]]:
        first, second = schema
        try:
            fetch_values(first["property_id"], search_query=SEARCH)
        except ai_filter.SmartFilterGroundingError as error:
            grounding.refusals.append((error.status_code, error.code))
            faults.error = None
            values = fetch_values(second["property_id"], search_query=SEARCH)
            grounding.values[second["field"]] = sorted(values)
            raise
        return []

    monkeypatch.setattr(ai_filter, "_run_smart_agent", run)

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "ai_filter_grounding_unavailable"
    assert grounding.refusals == [(503, "ai_filter_grounding_unavailable")]
    # Nothing was handed for the first field; the second got its verdict from
    # a read of its own, and the withheld trace's URL is not in it.
    assert grounding.values == {LINKS_KEY: [kept[1]]}
    assert not any(url in json.dumps(grounding.values) for url in withheld)
    # The failed statement and the second field's read of its own.
    assert len(faults.fired) == 1
    assert len([kind for kind, _ in faults.sent if kind == "evidence"]) == 2
    assert "://" not in response.content.decode()


# --- Fields asked in separate turns -------------------------------------------------


def model_turn(*calls: Any) -> Any:
    """A completion of the model that makes the tool ``calls`` (none: it ends)."""
    message = SimpleNamespace(content="", tool_calls=list(calls))
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def ask_in_separate_turns(monkeypatch: pytest.MonkeyPatch, *keys: str) -> None:
    """Run the real tool loop (``ai_filter._run_smart_agent``) with a model that
    asks for the values of one of ``keys`` in each turn, and then ends. The
    loop prepares the lookups of a turn only where it asks for two or more, so
    it prepares none here."""
    turns = [
        model_turn(lookup_call(attribute_field(key)["property_id"])) for key in keys
    ]
    turns.append(model_turn())

    class Model:
        def __init__(self, **kwargs: Any) -> None:
            self.turns = iter(turns)

        def _get_completion_with_tools(self, *args: Any, **kwargs: Any) -> Any:
            return next(self.turns)

    monkeypatch.setattr("agentic_eval.core.llm.llm.LLM", Model)
    monkeypatch.setattr(ai_filter, "_run_smart_agent", RUN_SMART_AGENT)


def test_fields_asked_in_separate_turns_read_their_evidence_separately(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    # The limit of the union read: it covers the lookups of one model turn. A
    # model that asks for one field in each turn gets an evidence statement in
    # each, for the traces the memo does not hold yet, so two fields over
    # different traces send two. Fails where the union is read for every field
    # of the schema, whatever the turns (one statement over all three traces).
    #
    # The second statement fails, so the test does not depend on how long a
    # real statement takes (two of them can overrun the request wall under
    # load, which is what the union read is for, and which a test of the 200
    # answer would meet): the request is unavailable and the memo holds no
    # entry for the traces of the failed statement, only those of the first.
    kept, third, withheld = seed_different_traces(seeded, organization, workspace)
    faults = install_faults(monkeypatch)
    memos = record_request_memos(monkeypatch)
    ask_in_separate_turns(monkeypatch, RECORDINGS_KEY, LINKS_KEY)

    def second_statement_fails(
        sql: str, params: dict[str, Any], settings: dict[str, Any], timeout_ms: int
    ) -> list[dict[str, Any]]:
        if "groupUniqArrayIf" in sql and evidence_reads(faults):
            faults.error = evidence_unavailable()
        return faults(sql, params, settings, timeout_ms)

    monkeypatch.setattr(
        simulation_recordings, "evidence_execute", second_statement_fails
    )

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY, LINKS_KEY)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "ai_filter_grounding_unavailable"
    body = response.content.decode()
    assert "://" not in body
    assert withheld not in body
    assert kept not in body
    assert third not in body
    ids = seeded.trace_ids
    # Two statements were sent and the second, over the third trace, failed.
    assert evidence_reads(faults) == [{ids["withheld"], ids["kept"]}, {ids["third"]}]
    assert [(kind, set(traces)) for kind, traces in faults.fired] == [
        ("evidence", {ids["third"]})
    ]
    assert [read.metadata.query_complete for read in grounding.reads] == [True, False]
    # The memo keeps what the first statement read, and nothing of the failed
    # one.
    assert memos
    assert {key[1][1] for key in evidence_entries(memos[-1])} == {
        ids["withheld"],
        ids["kept"],
    }


# --- A sampled value read -----------------------------------------------------------


@pytest.mark.parametrize("level", ["traces", "full"], ids=["withheld", "kept"])
def test_sampled_grounding_is_refused_as_too_broad(
    auth_client, observe_project, organization, workspace, grounding, level
):
    call = linked_call(organization, workspace, level)
    large = _Large(observe_project)
    # The large-trace fixture: 1,500 spans, the root holding its URL under a
    # key that names no recording, as a typed value beside the JSON overflow
    # lane, and only the last span linking the call.
    large.trace("large", Shape(link="last", call=str(call.id)), recent=True)

    response = grounding.ask(auth_client, large, OTHER_KEY)

    # The value read is a sample, so the grounding is refused as too broad, by
    # design, whether the trace keeps its URLs or not: nothing is handed to
    # the model or answered.
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "ai_filter_grounding_too_broad"
    assert grounding.refusals == [(422, "ai_filter_grounding_too_broad")]
    assert grounding.values == {}
    (read,) = grounding.reads
    assert read.metadata.query_complete is False
    assert read.metadata.query_error_code == "sample_limit"
    assert "://" not in response.content.decode()


# --- The recording check runs in the request wall -----------------------------------

REQUEST_WALL_MS = ai_filter.SMART_FILTER_REQUEST_WALL_MS
VALUE_READ_WALL_MS = ai_filter.SMART_FILTER_VALUE_READ_WALL_MS
RESERVE_MS = ai_filter.SMART_FILTER_RECORDING_CHECK_RESERVE_MS
# An evidence statement that outlasts the value read wall, but fits what the
# request wall leaves after the reserve.
SLOW_EVIDENCE_MS = VALUE_READ_WALL_MS + 500
# One that outlasts even that.
STUCK_EVIDENCE_MS = REQUEST_WALL_MS - RESERVE_MS + 500


def make_first_read_cold() -> None:
    """Drop what a first evidence read builds: the query client and the two
    cached statement texts. The read the test sends is then the first."""
    reset_v2_query_client()
    simulation_recordings.evidence_aliases_sql.cache_clear()
    simulation_recordings._holds_settings_clause.cache_clear()


class EvidenceCost:
    """Stands in for ``simulation_recordings.evidence_execute`` with an
    evidence statement (the one with ``groupUniqArrayIf``) that takes
    ``cost_ms`` on ``clock``. Handed less than that as its timeout it raises
    ``TimeoutError``, as the client's socket does; otherwise it runs for real
    and the clock moves forward by what the cost is more than the real run
    took, so the statement takes the cost in all, not that and its real time
    as well. The size probe passes through. ``timeouts`` are the timeouts
    handed to the evidence statement."""

    def __init__(self, clock: OffsetClock, cost_ms: int) -> None:
        self.base = simulation_recordings.evidence_execute
        self.clock = clock
        self.cost_ms = cost_ms
        self.timeouts: list[int] = []

    def __call__(
        self,
        sql: str,
        params: dict[str, Any],
        settings: dict[str, Any],
        timeout_ms: int,
    ) -> list[dict[str, Any]]:
        if "groupUniqArrayIf" not in sql:
            return self.base(sql, params, settings, timeout_ms)
        self.timeouts.append(timeout_ms)
        if timeout_ms < self.cost_ms:
            raise TimeoutError("evidence statement timed out")
        started = time.perf_counter()
        rows = self.base(sql, params, settings, timeout_ms)
        real_seconds = time.perf_counter() - started
        self.clock.advance(max(self.cost_ms / 1000 - real_seconds, 0.0))
        return rows


def slow_evidence(monkeypatch: pytest.MonkeyPatch, cost_ms: int) -> EvidenceCost:
    """One clock for the request, the first read cold, and an evidence
    statement of ``cost_ms``."""
    clock = OffsetClock()
    use_clock(monkeypatch, clock)
    cost = EvidenceCost(clock, cost_ms)
    monkeypatch.setattr(simulation_recordings, "evidence_execute", cost)
    make_first_read_cold()
    return cost


# Both tests below fail with the selector's evidence deadline taken from the
# value read wall again (the evidence statement is then handed under four
# seconds, less than either statement costs): the first no longer reaches its
# verdict, the second is handed no more than the value read wall.


def test_grounding_reaches_its_verdict_where_the_check_outlasts_the_value_wall(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    withheld, kept = seed_kept_and_withheld(seeded, organization, workspace)
    cost = slow_evidence(monkeypatch, SLOW_EVIDENCE_MS)

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert_complete(grounding)
    # The kept URL is handed to the model, the withheld one is not.
    assert grounding.values == {RECORDINGS_KEY: [kept]}
    assert withheld not in json.dumps(grounding.values)
    assert grounding.refusals == []
    # The evidence statement was handed more than the value read wall, and no
    # more than what the request wall leaves after the reserve. One evidence
    # statement decides both roots of the page.
    assert len(cost.timeouts) == 1
    assert all(
        SLOW_EVIDENCE_MS <= timeout <= REQUEST_WALL_MS - RESERVE_MS
        for timeout in cost.timeouts
    )


def test_grounding_is_unavailable_where_the_check_outlasts_the_request_wall(
    auth_client, seeded, organization, workspace, grounding, monkeypatch
):
    withheld, kept = seed_kept_and_withheld(seeded, organization, workspace)
    cost = slow_evidence(monkeypatch, STUCK_EVIDENCE_MS)

    response = grounding.ask(auth_client, seeded, RECORDINGS_KEY)

    # No verdict is reached: the grounding is unavailable and no value is
    # handed to the model, the kept URL included.
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "ai_filter_grounding_unavailable"
    assert grounding.refusals == [(503, "ai_filter_grounding_unavailable")]
    assert grounding.values == {}
    (read,) = grounding.reads
    assert read.metadata.query_complete is False
    assert read.metadata.query_error_code == "query_failed"
    body = response.content.decode()
    assert "://" not in body
    assert withheld not in body
    assert kept not in body
    # The statement was handed more than the value read wall (so the check had
    # the request wall) and no more than the request wall less the reserve (so
    # the check does not take what the rest of the request needs).
    assert cost.timeouts
    assert all(
        VALUE_READ_WALL_MS < timeout <= REQUEST_WALL_MS - RESERVE_MS
        for timeout in cost.timeouts
    )


# The selector's own recording check budget (the caller's wall less the reserve,
# the 25 ms floor, the default branch) is tested without a database or
# ClickHouse in test_attribute_read_recording_check_budget.
