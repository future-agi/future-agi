"""The trace detail, the span detail by its bare id and the voice call detail
decide the recordings of their trace by every version of its spans, as the lists
do.

TrajectDB keeps the newest state of a span only. What an earlier state named (a
call, a provider's call, the simulation origin mark and its runs) is kept in an
append-only table written with the spans, and each detail asks it on every
request (the provenance statement). So where the newest version of a span names
nothing, an earlier one naming a run that keeps no recordings withholds them, one
naming a run that keeps them serves them, and one that cannot be checked serves
the trace with no URL at all. A deleted span counts like a replaced one. A lookup
that fails or runs out of time leaves the detail unavailable; one that passes the
memory limit, holds more names than the read takes, or cannot be read back serves
the trace in strict mode.

The versions are stored by the production writer, one after the other, and every
detail is requested over HTTP. Unless a test makes one, the organization has no
simulation run, no hosted job and no call.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.cache import cache
from django.db import OperationalError
from rest_framework import status

from simulate.models import HostedHarnessJob
from simulate.models.test_execution import CallExecution
from simulate.utils import recording_visibility
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.simulation_recordings import (
    DetailTraceEvidence,
    read_detail_trace_evidence,
)
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
)
from tracer.services.trajectdb import trace_detail_reads
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbRateLimitError,
    TrajectDbTimeoutError,
    TrajectDbUnavailableError,
)
from tracer.services.trajectdb.writers import deletes
from tracer.tests._tdb_seed import seed_spans
from tracer.tests.test_recording_resource_trigger import _job_without_run_test
from tracer.tests.test_recording_responses_tracer import _statement_kind
from tracer.tests.test_simulation_call_recordings import (
    LINK_PLACES,
    RECORDING_URL,
    _assert_no_run,
    _linked_elsewhere,
    linked_attributes,
    linked_call,
)
from tracer.views import observation_span as span_views
from tracer.views import trace as trace_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

RUN_ID_KEY = "fi.simulation.run_id"
RUN_TEST_ID_KEY = "fi.simulation.run_test_id"
DOCS_URL = "https://docs.example.test/page"
START = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


# --- What a version of a span holds --------------------------------------------------


def _marked(**references: Any) -> dict[str, str]:
    """The simulation origin mark, with the run references given."""
    keys = {"run_id": RUN_ID_KEY, "run_test_id": RUN_TEST_ID_KEY}
    return {
        RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
        **{keys[name]: str(value) for name, value in references.items()},
    }


def _in_attributes(names: dict[str, Any]) -> dict[str, Any]:
    return {"span_attributes": names}


def _in_metadata(names: dict[str, Any]) -> dict[str, Any]:
    return {"metadata": names}


def _in_resource(names: dict[str, Any]) -> dict[str, Any]:
    return {"resource_attributes": names}


def _link_at(place: str) -> dict[str, Any]:
    """A version linking a call the organization does not have, at one of the
    places the link resolver reads beside the link attribute."""
    attributes, metadata = _linked_elsewhere(place, uuid.uuid4())
    return {"span_attributes": attributes, "metadata": metadata or {}}


# What an earlier version alone holds, each withholding the trace with no URL left
# in an organization with no run: the origin mark with no run, or with one that is
# not the organization's, and a call link that names none of its calls.
UNCHECKED: list[Any] = [
    pytest.param(lambda: _in_attributes(_marked()), id="origin-mark-in-attributes"),
    pytest.param(lambda: _in_metadata(_marked()), id="origin-mark-in-metadata"),
    pytest.param(lambda: _in_resource(_marked()), id="origin-mark-in-resource"),
    pytest.param(
        lambda: _in_resource(_marked(run_test_id=uuid.uuid4())),
        id="unknown-run-in-resource",
    ),
    pytest.param(
        lambda: _in_attributes({SIMULATION_MARK_KEY: str(uuid.uuid4())}),
        id="call-link-naming-no-call",
    ),
    *(
        pytest.param(lambda place=place: _link_at(place), id=f"link-in-{place}")
        for place in LINK_PLACES
    ),
]


# --- The details -----------------------------------------------------------------------


class Versions:
    """One trace of the project, a voice call whose newest version holds its
    recordings and an ordinary URL and names nothing. Each older version is
    stored first, under the same ids."""

    def __init__(self, project: Any) -> None:
        self.project = project
        self.trace_id = str(uuid.uuid4())
        self.root = self.span(
            "root",
            observation_type="conversation",
            span_attributes={**linked_attributes(None), "docs.page": DOCS_URL},
        )

    def span(self, name: str, **values: Any) -> dict[str, Any]:
        return {
            "id": uuid.uuid4().hex[:16],
            "trace_id": self.trace_id,
            "project_id": str(self.project.id),
            "org_id": str(self.project.organization_id),
            "parent_span_id": None,
            "name": name,
            "observation_type": "llm",
            "status": "OK",
            "start_time": START,
            "end_time": START + timedelta(seconds=30),
            "latency_ms": 30_000,
            "provider": "vapi",
            "span_attributes": {},
            "metadata": {},
            "resource_attributes": {},
            "created_at": START,
            "updated_at": START,
            **values,
        }

    def store(
        self, *earlier: dict[str, Any], others: tuple[dict[str, Any], ...] = ()
    ) -> Versions:
        """Store the versions of the root in order, the newest last, and
        ``others``."""
        for version in earlier:
            seed_spans([{**self.root, "name": "earlier content", **version}])
        seed_spans([self.root, *others])
        cache.clear()
        return self

    def stored_states(self) -> int:
        return get_trajectdb_client().query(
            "SELECT count() FROM spans WHERE project_id = {p:String}"
            " AND trace_id = {t:String}",
            {"p": str(self.project.id), "t": self.trace_id},
        ).scalar()  # fmt: skip


@pytest.fixture
def versions(observe_project: Any) -> Versions:
    return Versions(observe_project)


class Statements:
    """The evidence read's executor, with each statement it was given. ``error``
    is raised for every statement; ``rewrite`` changes the rows of each."""

    def __init__(self) -> None:
        self.execute = simulation_recordings.evidence_execute
        self.sent: list[tuple[str, dict[str, Any], int]] = []
        self.error: Exception | None = None
        self.rewrite: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def __call__(
        self, sql: str, params: Any, settings: Any, timeout_ms: int
    ) -> list[dict[str, Any]]:
        self.sent.append((_statement_kind(sql), dict(params), timeout_ms))
        if self.error is not None:
            raise self.error
        rows = self.execute(sql, params, settings, timeout_ms)
        return rows if self.rewrite is None else [self.rewrite(row) for row in rows]

    def kinds(self) -> list[str]:
        return [kind for kind, _params, _timeout in self.sent]


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> Statements:
    recorded = Statements()
    monkeypatch.setattr(simulation_recordings, "evidence_execute", recorded)
    return recorded


DETAILS: dict[str, Callable[[Versions], tuple[str, dict[str, str]]]] = {
    "trace-detail": lambda one: (f"/tracer/trace/{one.trace_id}/", {}),
    "span-detail": lambda one: (f"/tracer/observation-span/{one.root['id']}/", {}),
    "voice-call-detail": lambda one: (
        "/tracer/trace/voice_call_detail/",
        {"trace_id": one.trace_id},
    ),
}


@pytest.fixture(params=list(DETAILS))
def detail(request: pytest.FixtureRequest, auth_client: Any) -> Any:
    """GET one of the three details of a trace: ``detail(versions)``."""

    def get(one: Versions) -> Any:
        cache.clear()
        path, query = DETAILS[request.param](one)
        return auth_client.get(path, query)

    get.kind = request.param  # type: ignore[attr-defined]
    return get


def _text(response: Any) -> str:
    assert response.status_code == status.HTTP_200_OK, response.content
    return json.dumps(response.json()["result"], default=str)


def assert_kept(response: Any) -> None:
    """The recordings and the ordinary URL are served as stored."""
    text = _text(response)
    assert RECORDING_URL in text
    assert DOCS_URL in text


def assert_strict(response: Any) -> None:
    """The newest version is served, with no URL at all."""
    text = _text(response)
    assert "ended" in text
    assert "earlier content" not in text
    assert "://" not in text


def assert_unavailable(response: Any) -> None:
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "://" not in response.content.decode()


# --- What an earlier version names ------------------------------------------------------


@pytest.mark.parametrize("earlier", [0, 1, 3])
def test_a_detail_serves_urls_where_no_version_names_anything(
    detail: Any,
    versions: Versions,
    statements: Statements,
    organization: Any,
    earlier: int,
) -> None:
    _assert_no_run(organization)
    versions.store(*({"name": f"version {number}"} for number in range(earlier)))
    assert versions.stored_states() == 1

    assert_kept(detail(versions))
    # The versions are asked about, and nothing else is read: every live span of
    # the trace is served, and the gate reads those itself.
    assert statements.kinds() == ["provenance"]


@pytest.mark.parametrize("place", [_in_attributes, _in_metadata, _in_resource])
@pytest.mark.parametrize("level", ["traces", "full"])
def test_a_detail_follows_the_run_an_earlier_version_names(
    detail: Any,
    versions: Versions,
    organization: Any,
    workspace: Any,
    level: str,
    place: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    call = linked_call(organization, workspace, level)
    run_test = call.test_execution.run_test_id
    versions.store(place(_marked(run_test_id=run_test)))

    response = detail(versions)

    if level == "full":
        assert_kept(response)
    else:
        assert_strict(response)


@pytest.mark.parametrize("level", ["traces", "full"])
def test_a_detail_follows_the_call_an_earlier_version_links(
    detail: Any, versions: Versions, organization: Any, workspace: Any, level: str
) -> None:
    call = linked_call(organization, workspace, level)
    versions.store(_in_attributes({SIMULATION_MARK_KEY: str(call.id)}))

    response = detail(versions)

    if level == "full":
        assert_kept(response)
    else:
        assert_strict(response)


@pytest.mark.parametrize("level", ["traces", "full"])
def test_a_detail_follows_the_run_of_an_organization_with_only_a_hosted_job(
    detail: Any, versions: Versions, organization: Any, workspace: Any, level: str
) -> None:
    job = _job_without_run_test(organization, workspace)
    HostedHarnessJob._base_manager.filter(id=job.id).update(artifact_level=level)
    versions.store(_in_resource(_marked(run_id=job.run_id)))

    response = detail(versions)

    if level == "full":
        assert_kept(response)
    else:
        assert_strict(response)


@pytest.mark.parametrize("make", UNCHECKED)
def test_a_detail_serves_no_url_where_an_earlier_version_cannot_be_checked(
    detail: Any,
    versions: Versions,
    organization: Any,
    make: Callable[[], dict[str, Any]],
) -> None:
    _assert_no_run(organization)
    versions.store(make())
    # The store itself holds only the version that names nothing.
    assert versions.stored_states() == 1

    assert_strict(detail(versions))


def test_a_detail_remembers_a_name_through_later_versions(
    detail: Any, versions: Versions, organization: Any
) -> None:
    _assert_no_run(organization)
    versions.store(_in_attributes(_marked()), {}, {"name": "third"})

    assert_strict(detail(versions))


def test_a_detail_is_strict_where_one_of_two_earlier_versions_is_withheld(
    detail: Any, versions: Versions, organization: Any, workspace: Any
) -> None:
    kept = linked_call(organization, workspace, "full")
    withheld = linked_call(organization, workspace, "traces")
    versions.store(
        _in_attributes({SIMULATION_MARK_KEY: str(withheld.id)}),
        _in_attributes({SIMULATION_MARK_KEY: str(kept.id)}),
    )

    assert_strict(detail(versions))


def test_a_detail_counts_what_a_deleted_span_named(
    detail: Any, versions: Versions, organization: Any
) -> None:
    _assert_no_run(organization)
    gone = versions.span("gone", span_attributes=_marked())
    versions.store(others=(gone,))
    deletes.delete_spans([(versions.project.id, versions.trace_id, gone["id"])])
    assert versions.stored_states() == 1

    assert_strict(detail(versions))


def test_a_detail_leaves_out_the_versions_of_another_project(
    detail: Any, versions: Versions, organization: Any
) -> None:
    # Trace ids repeat across projects: another customer's trace of the same id
    # says nothing about this one.
    _assert_no_run(organization)
    foreign = {
        **versions.root,
        "project_id": str(uuid.uuid4()),
        "org_id": str(uuid.uuid4()),
    }
    seed_spans([{**foreign, "span_attributes": _marked()}])
    versions.store()

    assert_kept(detail(versions))


# --- A provider's call id in an earlier version ------------------------------------------


def _pulled(provider_call_id: str) -> dict[str, Any]:
    return _in_attributes({"raw_log": json.dumps({"id": provider_call_id})})


def test_a_provider_call_id_names_no_call_in_an_organization_without_any(
    detail: Any, versions: Versions, organization: Any
) -> None:
    _assert_no_run(organization)
    versions.store(_pulled(f"vapi-{uuid.uuid4().hex}"))

    assert_kept(detail(versions))


@pytest.mark.parametrize("level", ["traces", "full"])
def test_a_detail_follows_the_call_of_an_earlier_provider_call_id(
    detail: Any, versions: Versions, organization: Any, workspace: Any, level: str
) -> None:
    call = linked_call(organization, workspace, level)
    provider_call_id = f"vapi-{uuid.uuid4().hex}"
    CallExecution._base_manager.filter(id=call.id).update(
        customer_call_id=provider_call_id
    )
    versions.store(_pulled(provider_call_id))

    response = detail(versions)

    if level == "full":
        assert_kept(response)
    else:
        assert_strict(response)


# --- What the gate reads beside the root ---------------------------------------------------


@pytest.mark.parametrize(
    "held",
    ["child-span", "parentless-span", "root-resource", "child-resource", "trace-row"],
)
def test_a_detail_withholds_where_the_mark_is_held_off_the_root(
    detail: Any, versions: Versions, organization: Any, held: str
) -> None:
    # The root names nothing in what it serves: the view must hand each of these
    # to the gate.
    _assert_no_run(organization)
    parent = versions.root["id"]
    others: tuple[dict[str, Any], ...] = ()
    if held == "child-span":
        others = (
            versions.span("child", parent_span_id=parent, span_attributes=_marked()),
        )
    elif held == "parentless-span":
        others = (versions.span("other", span_attributes=_marked()),)
    elif held == "root-resource":
        versions.root["resource_attributes"] = _marked()
    elif held == "child-resource":
        others = (
            versions.span(
                "child", parent_span_id=parent, resource_attributes=_marked()
            ),
        )
    versions.store(others=others)
    if held == "trace-row":
        # Keep twin: without the row the trace is served as stored.
        assert_kept(detail(versions))
        Trace.objects.create(
            id=versions.trace_id,
            project=versions.project,
            name="call",
            metadata=_marked(),
        )

    assert_strict(detail(versions))


def _forget_organization(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """Make the organization unknown to the gate only: the project scope of the
    request is read with the request's own organization still."""
    if kind != "span-detail":
        monkeypatch.setattr(
            simulation_recordings, "request_organization", lambda _request: None
        )
        return
    read = span_views.read_span_detail

    def read_then_forget(**kwargs: Any) -> Any:
        found = read(**kwargs)
        monkeypatch.setattr(
            span_views, "_get_request_organization", lambda _request: None
        )
        return found

    monkeypatch.setattr(span_views, "read_span_detail", read_then_forget)


@pytest.mark.parametrize("earlier", ["nothing", "kept-call", "provider-call-id"])
def test_a_detail_withholds_any_earlier_name_where_the_organization_is_unknown(
    detail: Any,
    versions: Versions,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
    earlier: str,
) -> None:
    kept = linked_call(organization, workspace, "full")
    versions.store(
        {
            "nothing": {},
            "kept-call": _in_attributes({SIMULATION_MARK_KEY: str(kept.id)}),
            "provider-call-id": _pulled(f"vapi-{uuid.uuid4().hex}"),
        }[earlier]
    )
    # Keep twin: the organization is known.
    assert_kept(detail(versions))

    _forget_organization(monkeypatch, detail.kind)
    response = detail(versions)

    # No name can be checked, so any of them withholds; a trace that never named
    # anything is served as stored.
    if earlier == "nothing":
        assert_kept(response)
    else:
        assert_strict(response)


# --- A lookup that does not answer ------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ReadDeadlineExceeded("read deadline exceeded"), id="deadline"),
        pytest.param(
            TrajectDbTimeoutError("timeout exceeded", code=159), id="server-timeout"
        ),
        pytest.param(TrajectDbUnavailableError("busy", status=503), id="unavailable"),
        pytest.param(TrajectDbConnectionError("reset"), id="connection"),
        pytest.param(RuntimeError("down"), id="failure"),
    ],
)
def test_a_detail_is_unavailable_when_the_version_lookup_fails(
    detail: Any, versions: Versions, statements: Statements, error: Exception
) -> None:
    versions.store()
    # Keep twin: the lookup answers, and finds nothing.
    assert_kept(detail(versions))

    statements.error = error

    assert_unavailable(detail(versions))


def test_a_detail_is_strict_when_the_version_lookup_passes_the_memory_limit(
    detail: Any, versions: Versions, statements: Statements
) -> None:
    versions.store()
    statements.error = TrajectDbRateLimitError("memory limit", status=400, code=241)

    assert_strict(detail(versions))


@pytest.mark.parametrize("column", simulation_recordings._PROVENANCE_COLUMNS)
def test_a_detail_is_strict_where_a_recorded_name_cannot_be_read(
    detail: Any,
    versions: Versions,
    statements: Statements,
    organization: Any,
    workspace: Any,
    column: str,
) -> None:
    # TrajectDB answers a column its table lacks with NULL and no error, so a NULL
    # does not say that the version named nothing.
    kept = linked_call(organization, workspace, "full")
    versions.store(_in_attributes({SIMULATION_MARK_KEY: str(kept.id)}))
    # Keep twin: read whole, the version names a run that keeps its recordings.
    assert_kept(detail(versions))

    statements.rewrite = lambda row: {**row, column: None}

    assert_strict(detail(versions))


@pytest.mark.parametrize(("cap", "strict"), [(2, False), (1, True)])
def test_a_detail_is_strict_where_the_versions_name_more_than_the_read_takes(
    detail: Any,
    versions: Versions,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
    cap: int,
    strict: bool,
) -> None:
    versions.store(
        *(
            _in_attributes(
                {
                    SIMULATION_MARK_KEY: str(
                        linked_call(organization, workspace, "full").id
                    )
                }
            )
            for _ in range(2)
        )
    )
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_CAP", cap)

    response = detail(versions)

    if strict:
        assert_strict(response)
    else:
        assert_kept(response)


def test_a_detail_is_unavailable_when_the_call_lookup_fails(
    detail: Any,
    versions: Versions,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = linked_call(organization, workspace, "full")
    versions.store(_in_attributes({SIMULATION_MARK_KEY: str(kept.id)}))
    # Keep twin: the lookup finds the call, whose run keeps its recordings.
    assert_kept(detail(versions))

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("lookup unavailable")

    monkeypatch.setattr(recording_visibility, "withheld_linked_call_ids", fail)

    assert_unavailable(detail(versions))


# --- The read itself --------------------------------------------------------------------------


def _read(versions: Versions, **options: Any) -> DetailTraceEvidence:
    return read_detail_trace_evidence(
        versions.project.id,
        versions.trace_id,
        **{
            "unserved_rows": True,
            "deadline": ReadDeadline.start(20_000),
            **options,
        },
    )


@pytest.mark.parametrize(
    ("unserved", "kinds"),
    [(False, ["provenance"]), (True, ["probe", "evidence", "provenance"])],
)
def test_the_read_takes_the_whole_trace_where_a_live_span_is_not_served(
    versions: Versions, statements: Statements, unserved: bool, kinds: list[str]
) -> None:
    call = str(uuid.uuid4())
    versions.store(_in_attributes({SIMULATION_MARK_KEY: call}))
    started: list[ReadDeadline] = []

    def start() -> ReadDeadline:
        started.append(ReadDeadline.start(5_000))
        return started[-1]

    found = _read(versions, unserved_rows=unserved, deadline=start)

    assert statements.kinds() == kinds
    (element,) = found.elements
    assert element.links == {call}
    assert not found.strict
    # The wall starts once, and every statement runs under what is left of it.
    assert len(started) == 1
    assert all(0 < timeout <= 5_000 for _kind, _params, timeout in statements.sent)


@pytest.mark.parametrize("bound", ["EVIDENCE_MAX_ROWS", "EVIDENCE_PAGE_ROWS"])
@pytest.mark.parametrize("over", [0, 1])
def test_the_read_sets_aside_a_trace_with_more_spans_than_it_takes(
    versions: Versions,
    statements: Statements,
    monkeypatch: pytest.MonkeyPatch,
    bound: str,
    over: int,
) -> None:
    versions.store(others=(versions.span("a"), versions.span("b")))
    monkeypatch.setattr(simulation_recordings, bound, 3 - over)

    found = _read(versions)

    # At the bound the trace is read, and names nothing. Over it, it is counted,
    # not read, and served in strict mode.
    assert found == DetailTraceEvidence(strict=bool(over))
    assert ("evidence" in statements.kinds()) is not bool(over)


def test_the_read_is_unavailable_where_the_store_has_no_span_of_the_trace(
    versions: Versions,
) -> None:
    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        _read(versions)

    assert raised.value.code == "recording_evidence_unavailable"


@pytest.mark.parametrize("unserved", [False, True])
def test_the_read_out_of_wall_sends_nothing_and_is_unavailable(
    versions: Versions, statements: Statements, unserved: bool
) -> None:
    versions.store()

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        # Spent before a statement is sent.
        _read(versions, unserved_rows=unserved, deadline=ReadDeadline.start(1))

    assert raised.value.code == "recording_evidence_unavailable"
    assert statements.sent == []


def test_a_detail_that_does_not_say_whether_it_served_every_span_reads_them_all(
    auth_client: Any,
    versions: Versions,
    statements: Statements,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    versions.store()
    read = span_views.read_span_detail

    def without_the_flag(**kwargs: Any) -> Any:
        found = read(**kwargs)
        return SimpleNamespace(
            spans=found.spans,
            evals=found.evals,
            resource_json_by_span=found.resource_json_by_span,
        )

    monkeypatch.setattr(span_views, "read_span_detail", without_the_flag)

    path, query = DETAILS["span-detail"](versions)
    assert_kept(auth_client.get(path, query))
    assert statements.kinds() == ["probe", "evidence", "provenance"]


@pytest.mark.parametrize("given", [True, False], ids=["endpoint-wall", "own-wall"])
def test_voice_call_detail_looks_versions_up_under_one_wall(
    auth_client: Any,
    versions: Versions,
    statements: Statements,
    monkeypatch: pytest.MonkeyPatch,
    given: bool,
) -> None:
    # The lookup runs under what is left of the endpoint's wall. A caller that
    # gives none has one started for it, once.
    versions.store()
    wall_ms = trace_views.VOICE_CALL_DETAIL_DEADLINE_MS
    starts: list[int] = []
    original = trace_views.TraceView._voice_call_detail

    def counted(view: Any, *args: Any, read_deadline: Any = None) -> Any:
        start = ReadDeadline.start

        def counting_start(total_ms: int, **kwargs: Any) -> ReadDeadline:
            starts.append(total_ms)
            return start(total_ms, **kwargs)

        monkeypatch.setattr(ReadDeadline, "start", staticmethod(counting_start))
        if given:
            assert read_deadline is not None
            return original(view, *args, read_deadline=read_deadline)
        return original(view, *args)

    monkeypatch.setattr(trace_views.TraceView, "_voice_call_detail", counted)

    path, query = DETAILS["voice-call-detail"](versions)
    assert_kept(auth_client.get(path, query))

    assert starts.count(wall_ms) == (0 if given else 1)
    ((kind, _params, timeout),) = statements.sent
    assert kind == "provenance"
    assert 0 < timeout <= wall_ms
