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
  unavailable (503) and nothing is handed to the model;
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
from tracer.services.clickhouse import read_budget
from tracer.services.clickhouse.attribute_reads import (
    AttributeReadSelector,
    AttributeValueRead,
)
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.query_service import reset_v2_query_client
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


# --- The recording check runs in the request wall -----------------------------------

REQUEST_WALL_MS = ai_filter.SMART_FILTER_REQUEST_WALL_MS
VALUE_READ_WALL_MS = ai_filter.SMART_FILTER_VALUE_READ_WALL_MS
RESERVE_MS = ai_filter.SMART_FILTER_RECORDING_CHECK_RESERVE_MS
# An evidence statement that outlasts the value read wall, but fits what the
# request wall leaves after the reserve.
SLOW_EVIDENCE_MS = VALUE_READ_WALL_MS + 500
# One that outlasts even that.
STUCK_EVIDENCE_MS = REQUEST_WALL_MS - RESERVE_MS + 500


class OffsetClock:
    """A monotonic clock plus an offset the test moves forward: the one clock
    of the request wall, the evidence deadline and the value read."""

    def __init__(self, base: Callable[[], float] = time.monotonic) -> None:
        self.base = base
        self.offset = 0.0

    def __call__(self) -> float:
        return self.base() + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += seconds


def use_clock(monkeypatch: pytest.MonkeyPatch, clock: OffsetClock) -> None:
    """Make ``clock`` the clock of every wall of the request: the deadlines
    (``read_budget``) and each value read selector, whose default clock is
    bound where the class is defined. The selector's constructor is wrapped
    in place, not replaced, as the module refers to the class by name."""
    monkeypatch.setattr(read_budget, "time", SimpleNamespace(monotonic=clock))
    construct = AttributeReadSelector.__init__

    def with_clock(self: AttributeReadSelector, *args: Any, **kwargs: Any) -> None:
        kwargs["clock"] = clock
        construct(self, *args, **kwargs)

    monkeypatch.setattr(AttributeReadSelector, "__init__", with_clock)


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


# --- The selector's recording check, on its own -------------------------------------


def check_recordings(
    monkeypatch: pytest.MonkeyPatch,
    clock: OffsetClock,
    selector: AttributeReadSelector,
    *,
    takes_seconds: float,
) -> list[int]:
    """Run the selector's recording check of one value with an evidence read
    that takes ``takes_seconds`` on ``clock`` and then fails. Returns the
    budgets (ms) the evidence reads were handed."""
    handed: list[int] = []

    def read_trace_evidence(keys: Any, *, execute: Any, deadline: Any, memo: Any):
        handed.append(deadline.total_ms)
        clock.advance(takes_seconds)
        raise simulation_recordings.TraceEvidenceUnavailable("evidence unavailable")

    monkeypatch.setattr(
        simulation_recordings, "spans_may_link_a_call", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(
        simulation_recordings, "read_trace_evidence", read_trace_evidence
    )
    selector._begin_operation()
    clock.advance(1.0)  # the attribute statements before the check
    values = [{"key": "value"}]
    withheld = selector._withheld_trace_keys(values, [("project", "trace")])
    assert withheld is None
    assert selector._values_unverified is True
    return handed


def frozen_clock() -> OffsetClock:
    return OffsetClock(lambda: 100.0)


def test_recording_check_budget_is_the_callers_wall_less_the_reserve(monkeypatch):
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    outer = ReadDeadline(total_ms=9000, started=clock())
    selector = AttributeReadSelector(
        executor=SimpleNamespace(),
        wall_timeout_ms=4000,
        recording_check_deadline=outer,
        recording_check_reserve_ms=1500,
    )

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=2.0)

    # 9 s, less the 1 s the statements before the check took, less the reserve:
    # not the 3 s the selector's own wall had left.
    assert handed == [6500]
    # The selector's wall started at 100 s for 4 s and moves forward by the 2 s
    # the check took, so the next statement is not charged for it.
    assert selector._deadline == pytest.approx(106.0)


def test_recording_check_never_moves_the_selector_wall_past_the_callers(monkeypatch):
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    outer = ReadDeadline(total_ms=9000, started=clock())
    selector = AttributeReadSelector(
        executor=SimpleNamespace(),
        wall_timeout_ms=4000,
        recording_check_deadline=outer,
        recording_check_reserve_ms=1500,
    )

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=5.0)

    assert handed == [6500]
    # 5 s later the caller's wall has 3 s left, 1.5 s of them the reserve: the
    # selector's wall (4 s, moved forward by the 5 s the check took) stops there.
    assert selector._deadline == pytest.approx(106.0 + 1.5)


def test_recording_check_is_unavailable_where_only_the_reserve_is_left(monkeypatch):
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    # The caller's wall started 6.6 s ago; the check below runs 1 s later.
    outer = ReadDeadline(total_ms=9000, started=clock() - 6.6)
    selector = AttributeReadSelector(
        executor=SimpleNamespace(),
        wall_timeout_ms=4000,
        recording_check_deadline=outer,
        recording_check_reserve_ms=1500,
    )

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=0.0)

    # 1.4 s are left of the caller's wall, less than the reserve: no read is
    # sent and no verdict is reached.
    assert handed == []


def test_recording_check_without_the_callers_wall_runs_in_the_selector_wall(
    monkeypatch,
):
    clock = frozen_clock()
    use_clock(monkeypatch, clock)
    selector = AttributeReadSelector(executor=SimpleNamespace(), wall_timeout_ms=4000)

    handed = check_recordings(monkeypatch, clock, selector, takes_seconds=2.0)

    # What the selector's own wall had left, and the wall does not move.
    assert handed == [3000]
    assert selector._deadline == pytest.approx(104.0)
