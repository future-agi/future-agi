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
it is handed.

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
  unavailable (503) and nothing is handed to the model.

A value read that is a sample is refused as too broad (422) by design: on the
large-trace fixture, whose URL is a typed value beside the JSON overflow lane
on a trace of 1,500 spans, the grounding is refused whether the trace keeps
its URLs or not, and nothing is handed to the model.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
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
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests._ch_seed import seed_ch_spans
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


def recording_url(label: str) -> str:
    return f"https://recordings.example.test/{label}-{uuid.uuid4().hex[:8]}.wav"


def link_url(label: str) -> str:
    return f"https://docs.example.test/{label}-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def seeded(observe_project):
    yield _Seeded(observe_project)
    cache.clear()


def seed_trace(
    seeded: _Seeded, name: str, attributes: dict[str, Any], call_id: Any = None
) -> str:
    """Seed a recent trace named ``name``: a root span holding ``attributes``
    and, where ``call_id`` is given, a child span that links that call.
    Returns the trace id."""
    started = datetime.now(UTC) - timedelta(minutes=3)
    trace_id = str(uuid.uuid4())
    root = seeded._span(trace_id, None, "conversation", attributes, started)
    spans = [root]
    if call_id is not None:
        link = {SIMULATION_MARK_KEY: str(call_id)}
        spans.append(seeded._span(trace_id, root["id"], "tts", link, started))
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


class Grounding:
    """The smart filter's value grounding, as the model is handed it.

    Stands in for the model's tool loop (``ai_filter._run_smart_agent``) with
    one that asks the value tool once for each schema field, with ``SEARCH``,
    records the values handed back (``values``, by key, sorted) or the
    refusal the tool raised (``refusals``), and submits no filter. Every value
    read the tool sends is recorded as the real ``read_values`` returns it
    (``reads``). Each request starts all three afresh.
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
        for row in schema:
            try:
                values = fetch_values(row["property_id"], search_query=SEARCH)
            except ai_filter.SmartFilterGroundingError as error:
                self.refusals.append((error.status_code, error.code))
                raise
            self.values[row["field"]] = sorted(values)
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

    # One discarded read first: this test pins the gate, not how long a cold
    # first read takes inside the smart filter's value wall.
    grounding.ask(auth_client, seeded, RECORDINGS_KEY)
    faults.sent.clear()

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
