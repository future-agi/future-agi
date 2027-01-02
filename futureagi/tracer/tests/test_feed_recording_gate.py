"""The Error Feed serves a trace under the recording rules the rest of the
tracer applies.

An issue's success and representative previews, its Overview cards (input,
output, fail reel and judge reason), the passing trace's reel, the pattern
summary's key moments and the Traces tab's row input are all read from the
issue's traces. Each trace is decided as the trace list decides a row: by
its root span, its attributes_extra and resource attributes included, and by
every physical row of it, with the evidence read. The read starts where a root
names a call or a simulation mark, where the organization has a simulation
run, or where a probe finds a span of the traces with a resource mark. Where a
trace is linked to a simulation call whose run keeps no recordings, or to an
id that names no call of the organization, or carries a simulation mark no
call matches, everything the feed serves of it is served in strict mode, with
no URL at all, on the signed-in issue page and on the public issue link alike;
a trace that links no call is served as before. The passing trace's preview
and the pass reel of every card are read from the passing trace, so they are
gated by it, whatever the card's own trace. The RCA (synthesis, fix and
trail) is always served in strict mode, whatever traces it cites and whatever
the organization, the rest of its text kept. A step text highlighting split
into segments is served with none of a URL split across them, and a card
whose judge reason is its session's evaluation serves it in strict mode where
any trace of the session is withheld, each trace of the session read by its
root span as a row of it, also where the organization has no simulation run.

Where the gate's read of the traces' root spans, the probe, the evidence read
or a recording lookup fails, no content of the issue's traces is served: the
issue page answers unavailable, with the status, code and wording the trace
detail answers its own failed read with, and the public link answers as it
does for any read it cannot complete. An issue update is saved before its
detail is read back, so it is then answered as saved, with every preview in
strict mode, as the RCA always is.

An Omega step's span previews are read from its attributed span on the live
overview, and are gated with the step's trace, the attributed span's own links
counted as a row of it. Where that span's read fails, no verdict is reached:
the issue page answers its overview unavailable, and the public link leaves the
overview out, as it does any tab whose read fails.

The trace detail's Error Feed annotation of a span quotes the investigation of
its trace: the finding's statement and the attributions' explanations. It is
served as the trace detail serves the trace, on the signed-in trace detail and
on the public issue link's trace alike: with no URL at all where the trace is
withheld, and as stored where it is kept. Where a recording lookup fails, the
trace detail answers unavailable and the public link's trace is not found,
with none of the annotation.

The trace store's reads are stood in for; Postgres runs for real.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.db import OperationalError
from django.utils import timezone
from rest_framework import status

from model_hub.models.evals_metric import EvalTemplate
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    evidence_execute_for,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.models.trace import Trace
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    FeedIssueStatus,
    TraceErrorGroup,
)
from tracer.models.trace_grouping import TraceGroupingIssueState, TraceGroupingScope
from tracer.models.trace_investigation import (
    TraceInvestigationAttempt,
    TraceInvestigationAttribution,
    TraceInvestigationFinding,
    TraceInvestigationGroupingStatus,
    TraceInvestigationJob,
    TraceInvestigationKeyMoment,
    TraceInvestigationReport,
    TraceInvestigationSource,
)
from tracer.queries import feed
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
)
from tracer.tests.test_grouping_snapshot import _saved_report
from tracer.tests.test_simulation_call_recordings import (
    KEPT_LEVELS,
    linked_call,
    span_row,
)

pytestmark = pytest.mark.django_db

CLUSTER_ID = "E-RECORDINGS-1"
# The member trace linked to a simulation call whose run keeps no recordings.
CALL_TRACE = str(uuid.uuid4())
# A member trace and the issue's passing trace, neither linked to a call
# unless a test links the passing trace (``make_issue``).
PLAIN_TRACE = str(uuid.uuid4())
WORKING_TRACE = str(uuid.uuid4())
# A URL a trace that links no call holds: it is served as it is.
KEPT_URL = "https://docs.example.test/refund-policy"
# The file the recording URL ends with: what is left of it where only the
# part holding its scheme is left out.
RECORDING_FILE = RECORDING_URL.rsplit("/", 1)[-1]
SPAN_START = datetime(2026, 9, 22, 16, 27, tzinfo=UTC)
# The span the Omega finding's decisive attribution names (``_saved_report``).
ATTRIBUTED_SPAN = "0123456789abcdef"
# The resource attributes of a span a simulation marks, naming no call.
RESOURCE_MARK = {RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE}
# What the trace store returns of its heavy columns on a read that is not
# heavy.
LEAN_COLUMNS = {"attributes_extra": "", "resource_attrs": ""}
# A session of two traces: the earlier links the call, the later does not.
SESSION = str(uuid.uuid4())
EARLY_TURN = str(uuid.uuid4())
LATE_TURN = str(uuid.uuid4())


def _returning(value):
    return lambda *_args, **_kwargs: value


def _nested_link(call_id):
    """A link to ``call_id`` held as a nested object, as attributes_extra
    holds it."""
    return {"fi": {"simulator": {"call_execution_id": call_id}}}


class _TraceStore:
    """``get_reader()`` stand-in: each trace's root span, by project, the
    spans an Omega reel reads by id and the traces of each session; no trace
    has totals or an LLM span. As the trace store does, a read that is not
    heavy returns ``attributes_extra`` and ``resource_attrs`` empty.

    ``evidence`` holds the spans of each trace the evidence read finds
    (``evidence_execute_for``); a trace with none has no row.
    ``resource_marked`` holds the traces with a span whose resource
    attributes the probe finds a mark in. Where ``failure`` is set, the probe
    and the evidence read raise it. Where ``root_failure`` is set, a read of
    root spans with their heavy columns (the recording gate's own) raises it;
    a lean read does not. Where ``span_failure`` is set, a read of spans by
    id (the attributed spans an Omega reel reads) raises it.
    """

    def __init__(self):
        self.roots: list[SimpleNamespace] = []
        self.spans: list[dict] = []
        self.evidence: dict[str, list] = {}
        self.resource_marked: set[str] = set()
        self.sessions: dict[str, list[str]] = {}
        self.failure: Exception | None = None
        self.root_failure: Exception | None = None
        self.span_failure: Exception | None = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def add_trace(self, project, trace_id, attributes, *, extra=None, start=SPAN_START):
        """A trace whose root span holds ``attributes``, and ``extra`` in its
        attributes_extra, started at ``start``."""
        self.roots.append(
            SimpleNamespace(
                id=f"root-{trace_id[:8]}",
                project_id=str(project.id),
                trace_id=trace_id,
                parent_span_id="",
                start_time=start,
                attrs_string=attributes,
                attributes_extra=json.dumps(extra) if extra else "",
                resource_attrs="",
                metadata="",
                input=None,
                output=None,
                model=None,
            )
        )
        merged = {**attributes, **(extra or {})}
        self.evidence.setdefault(trace_id, []).append((merged, None))

    def add_span(self, trace_id, attributes, *, resources=None):
        """A child span of ``trace_id`` the feed never reads, holding
        ``attributes``, and ``resources`` as its resource attributes."""
        self.evidence.setdefault(trace_id, []).append((attributes, None, resources))
        if resources:
            self.resource_marked.add(trace_id)

    def add_attributed_span(self, trace_id, attributes, *, extra=None):
        """The child span of ``trace_id`` the Omega attribution names, holding
        ``attributes``, and ``extra`` in its attributes_extra."""
        self.spans.append(
            {
                "id": ATTRIBUTED_SPAN,
                "trace_id": trace_id,
                "name": "issue_refund",
                "operation_name": "issue_refund",
                "attrs_string": attributes,
                "attrs_number": {},
                "attrs_bool": {},
                "attributes_extra": json.dumps(extra) if extra else "",
                "metadata": "",
                "input": None,
                "output": None,
            }
        )
        merged = {**attributes, **(extra or {})}
        self.evidence.setdefault(trace_id, []).append((merged, None))

    def roots_by_trace_ids(
        self, trace_ids, *, project_id=None, include_heavy=False, **_
    ):
        if include_heavy and self.root_failure is not None:
            raise self.root_failure
        found = [
            root
            for root in self.roots
            if root.trace_id in trace_ids and root.project_id == str(project_id)
        ]
        if include_heavy:
            return found
        return [SimpleNamespace(**{**vars(root), **LEAN_COLUMNS}) for root in found]

    def root_ids_by_trace_ids(self, trace_ids, project_ids=None, **_):
        """The root of each trace in ``project_ids``, as ids only."""
        return {
            root.trace_id: (root.id, root.project_id)
            for root in self.roots
            if root.trace_id in trace_ids and root.project_id in (project_ids or ())
        }

    def root_trace_ids_matching(self, trace_ids, needle, *, project_id=None):
        """The traces whose stored root text holds ``needle`` (any case), as
        the trace store's prefilter matches it: before any recording rule."""
        needle = needle.lower()
        return [
            root.trace_id
            for root in self.roots
            if root.trace_id in trace_ids
            and root.project_id == str(project_id)
            and any(
                needle in str(text).lower()
                for text in (*root.attrs_string.values(), root.input)
                if text
            )
        ]

    def totals_by_trace_ids(self, trace_ids, project_ids=None):
        return {}

    def distinct_end_users_by_trace_ids(self, trace_ids, project_ids=None):
        return {}

    def cost_by_trace_ids(self, trace_ids, project_ids=None):
        return {}

    def first_span_by_type(self, trace_id, observation_type, *, project_id=None):
        return None

    def list_by_ids(self, span_ids, *, include_heavy=True, columns=None, **_):
        """The spans of ``span_ids``, each with ``columns`` only."""
        if self.span_failure is not None:
            raise self.span_failure
        return [
            {
                key: "" if key in LEAN_COLUMNS and not include_heavy else value
                for key, value in span.items()
                if columns is None or key in columns
            }
            for span in self.spans
            if span["id"] in span_ids
        ]

    def session_trace_ids_map(self, project_id, session_ids):
        return {sid: self.sessions[sid] for sid in session_ids if sid in self.sessions}

    def per_trace_root_span_start_times(self, trace_ids, project_ids=None):
        return {
            root.trace_id: root.start_time
            for root in self.roots
            if root.trace_id in trace_ids
        }

    def evidence_read(self, sql, params, settings, timeout_ms):
        """Stands in for ``simulation_recordings.evidence_execute``: answers
        the probe of the traces' resource marks, and the evidence read
        (``evidence_execute_for``)."""
        if self.failure is not None:
            raise self.failure
        if "AS ev_resource_mark" in sql:
            return [
                {
                    "ev_project_id": project_id,
                    "ev_trace_id": trace_id,
                    "ev_resource_mark": int(trace_id in self.resource_marked),
                }
                for project_id, trace_id in params["ev_pairs"]
                if self.evidence.get(trace_id)
            ]
        return evidence_execute_for(self.evidence)(sql, params, settings, timeout_ms)


@pytest.fixture
def trace_store(monkeypatch):
    """Stand in for the trace store and the evidence read; the issue page's
    reads that hold no trace content find nothing."""
    store = _TraceStore()
    monkeypatch.setattr(feed, "get_reader", lambda: store)
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute", store.evidence_read
    )
    for name, value in (
        ("is_voice_project", False),
        ("_user_and_session_counts", ({}, {})),
        ("_passing_baseline_trace_ids", []),
        ("_cluster_highlight_terms", []),
        ("_fetch_events_over_time_with_passing", []),
        ("_users_affected_in_window", 0),
        ("_project_scope_total", 10),
    ):
        monkeypatch.setattr(feed, name, _returning(value))
    return store


@pytest.fixture
def error_feed_licensed(monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", _returning(None))


def _eval_config(project):
    template = EvalTemplate.objects.create(
        name=f"Refund policy {uuid.uuid4().hex[:8]}",
        description="Scores the agent reply",
        organization=project.organization,
        workspace=project.workspace,
        config={"type": "pass_fail", "criteria": "Follows the refund policy"},
    )
    return CustomEvalConfig.objects.create(
        name="Refund policy",
        project=project,
        eval_template=template,
        config={"threshold": 0.5},
        mapping={"input": "input", "output": "output"},
        filters={},
    )


def _judge(config, trace_id, reason):
    """A span-target eval on ``trace_id`` whose judge reason is ``reason``."""
    EvalLogger.objects.create(
        trace_id=trace_id,
        observation_span_id=f"span-{uuid.uuid4().hex[:12]}",
        custom_eval_config=config,
        target_type=EvalTargetType.SPAN,
        output_float=0.2,
        eval_explanation=reason,
        eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
    )


def _scan_report(project, trace_id, kevinified, verbatim):
    """A current scan report on ``trace_id`` with one attributed key moment."""
    report = TraceInvestigationReport.objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        source=TraceInvestigationSource.LEGACY_SCAN,
        source_record_id=uuid.uuid4(),
        trace_id=trace_id,
        recorded_at=timezone.now(),
        is_current=True,
        has_issues=True,
        execution_status="completed",
        grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
    )
    TraceInvestigationKeyMoment.objects.create(
        report=report,
        ordinal=0,
        kevinified=kevinified,
        verbatim=verbatim,
        role="decisive",
        span_id="span-1",
        status="error",
        is_failure=True,
    )


@pytest.fixture
def make_issue(observe_project, organization, workspace, trace_store):
    """``make_issue(level, link, working_linked=False)``: a scanner issue of
    two member traces and its passing trace.

    ``CALL_TRACE`` is the newest member, so the detail shows it as the
    representative trace. Where ``level`` is given, it is linked to a
    simulation call whose run is kept at artifact level ``level``; where it is
    ``None``, the organization has no simulation run and the link names no
    call of it. ``link`` is where the trace holds it: ``"root"`` in its root
    span's attributes, ``"extra"`` nested in its root span's
    attributes_extra only, ``"child"`` in a child span only, ``"resource"``
    (a simulation mark, no call) in a child span's resource attributes only,
    or ``"none"`` nowhere. ``PLAIN_TRACE`` links no call. The passing
    ``WORKING_TRACE`` links none either, unless ``working_linked``: then it
    links the same call in its root span's attributes, as ``CALL_TRACE`` does
    with ``link`` of ``"root"``. Each member's root input and output, scan key
    moment and judge reason, and the passing trace's root input and output,
    quote a URL of its trace.
    """

    def make(level=None, link="root", working_linked=False):
        if level is None:
            call_id = str(uuid.uuid4())
        else:
            call_id = str(linked_call(organization, workspace, level).id)
        config = _eval_config(observe_project)
        now = timezone.now()
        cluster = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id=CLUSTER_ID,
            source=ClusterSource.SCANNER,
            error_type="tool_failure",
            issue_group="Tool Failures",
            title="Refund tool call failed",
            success_trace_id=WORKING_TRACE,
            first_seen=now - timedelta(days=1),
            last_seen=now,
        )
        working_url = RECORDING_URL if working_linked else KEPT_URL
        working_attributes = {
            "input.value": f"working input {working_url}",
            "output.value": f"working output {working_url}",
        }
        if working_linked:
            working_attributes[SIMULATION_MARK_KEY] = call_id
        trace_store.add_trace(observe_project, WORKING_TRACE, working_attributes)
        for trace_id, url, joined in (
            (PLAIN_TRACE, KEPT_URL, now - timedelta(hours=1)),
            (CALL_TRACE, RECORDING_URL, now),
        ):
            member = ErrorClusterTraces.objects.create(
                cluster=cluster, trace_id=trace_id
            )
            ErrorClusterTraces.no_workspace_objects.filter(pk=member.pk).update(
                created_at=joined
            )
            attributes = {
                "input.value": f"caller asked about {url}",
                "output.value": f"agent answered with {url}",
            }
            linked = trace_id == CALL_TRACE
            if linked and link == "root":
                attributes[SIMULATION_MARK_KEY] = call_id
            trace_store.add_trace(
                observe_project,
                trace_id,
                attributes,
                extra=_nested_link(call_id) if linked and link == "extra" else None,
            )
            if linked and link == "child":
                trace_store.add_span(trace_id, {SIMULATION_MARK_KEY: call_id})
            if linked and link == "resource":
                trace_store.add_span(trace_id, {}, resources=RESOURCE_MARK)
            _scan_report(
                observe_project, trace_id, f"Agent quoted {url}", f"here it is: {url}"
            )
            _judge(config, trace_id, f"The reply quoted {url}")
        return cluster

    return make


def _share_issue(auth_client, cluster):
    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "error_feed_issue",
            "resource_id": cluster.cluster_id,
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.json()
    return response.json()["result"]["token"]


def _assert_detail_gated(detail):
    """The representative preview is the withheld trace's, with no URL; the
    passing trace's preview is unchanged."""
    withheld = detail["representative_trace"]
    assert withheld["trace_id"] == CALL_TRACE
    assert "://" not in json.dumps(withheld)
    assert withheld["input"].startswith("caller asked about")
    assert detail["success_trace"] == {
        "trace_id": WORKING_TRACE,
        "input": f"working input {KEPT_URL}",
        "output": f"working output {KEPT_URL}",
    }


def _assert_overview_gated(overview):
    """The withheld trace's card, its pass reel included, carries no URL;
    the other card, with the passing trace's reel, and the other trace's key
    moment are unchanged."""
    cards = {card["id"]: card["evidence"] for card in overview["representative_traces"]}
    assert set(cards) == {CALL_TRACE, PLAIN_TRACE}
    withheld = cards[CALL_TRACE]
    for field in ("input", "output", "fail_reel", "judge_reason", "pass_reel"):
        assert "://" not in json.dumps(withheld[field]), field
    assert withheld["input"].startswith("caller asked about")
    assert len(withheld["fail_reel"]) == 1
    assert len(withheld["pass_reel"]) == 2
    kept = cards[PLAIN_TRACE]
    assert (kept["input"], kept["output"], kept["judge_reason"]) == (
        f"caller asked about {KEPT_URL}",
        f"agent answered with {KEPT_URL}",
        f"The reply quoted {KEPT_URL}",
    )
    assert [step["raw"] for step in kept["fail_reel"]] == [f"here it is: {KEPT_URL}"]
    assert [step["text"] for step in kept["pass_reel"]] == [
        f"working input {KEPT_URL}",
        f"working output {KEPT_URL}",
    ]
    moments = overview["pattern_summary"]["key_moments"]
    kept_moment = {
        "kevinified": f"Agent quoted {KEPT_URL}",
        "verbatim": f"here it is: {KEPT_URL}",
    }
    assert len(moments) == 2
    assert kept_moment in moments
    [withheld_moment] = [m for m in moments if KEPT_URL not in m["kevinified"]]
    assert "://" not in json.dumps(withheld_moment)


def _assert_rows_gated(rows):
    """The withheld trace's row input carries no URL; the other is unchanged."""
    inputs = {row["id"]: row["input"] for row in rows}
    assert "://" not in inputs[CALL_TRACE]
    assert inputs[CALL_TRACE].startswith("caller asked about")
    assert inputs[PLAIN_TRACE] == f"caller asked about {KEPT_URL}"


def _give_rca(cluster, evidence_trace_ids, url):
    """Store on ``cluster`` an RCA citing ``evidence_trace_ids`` whose
    synthesis, fix and trail each quote ``url``: the trail's reasoning text,
    a tool step's open args and result, and its synthesis frame. Returns the
    trail."""
    trail = [
        {"type": "reasoning", "text": f"The failing calls quote {url}"},
        {
            "type": "step_start",
            "call_id": "rca-1",
            "tool": "search_traces",
            "args": {"query": f"calls quoting {url}"},
        },
        {
            "type": "step_result",
            "call_id": "rca-1",
            "tool": "search_traces",
            "result": {"excerpt": f"agent answered with {url}"},
        },
        {
            "type": "synthesis",
            "synthesis": f"The agent quotes {url}",
            "fix": f"Stop quoting {url}",
            "confidence": "H",
        },
    ]
    cluster.rca_synthesis = f"The agent quotes {url}"
    cluster.rca_fix = f"Stop quoting {url}"
    cluster.rca_confidence = "H"
    cluster.rca_evidence_trace_ids = list(evidence_trace_ids)
    cluster.rca_trace = trail
    cluster.save(
        update_fields=[
            "rca_synthesis",
            "rca_fix",
            "rca_confidence",
            "rca_evidence_trace_ids",
            "rca_trace",
            "updated_at",
        ]
    )
    return trail


def _assert_rca_strict(rca, trail):
    """The RCA summary and trail carry no URL, their text otherwise served."""
    assert "://" not in json.dumps(rca)
    assert "://" not in json.dumps(trail)
    assert rca["synthesis"].startswith("The agent quotes")
    assert rca["fix"].startswith("Stop quoting")
    assert [frame["type"] for frame in trail] == [
        "reasoning",
        "step_start",
        "step_result",
        "synthesis",
    ]
    assert trail[0]["text"].startswith("The failing calls quote")


# Three ways a gated read reaches no verdict: the evidence read fails (the
# organization has a simulation run), or, where nothing else starts the read,
# the probe of the traces' resource marks fails, or the Postgres lookup of
# whether the organization has a simulation run fails.
UNAVAILABLE_CASES = [
    pytest.param(NO_RECORDING_LEVELS[0], "root", "trace_store", id="evidence-read"),
    pytest.param(None, "none", "trace_store", id="resource-mark-probe"),
    pytest.param(None, "none", "lookup", id="recording-lookup"),
]
UNAVAILABLE_READS = pytest.mark.parametrize(
    ("level", "link", "failure"), UNAVAILABLE_CASES
)
# On the signed-in issue page, a fourth: the gate's own read of the traces'
# root spans with their heavy columns fails. The public link answers any read
# it cannot complete alike, so it answers this one as it always did.
PAGE_UNAVAILABLE_READS = pytest.mark.parametrize(
    ("level", "link", "failure"),
    [*UNAVAILABLE_CASES, pytest.param(None, "none", "root_read", id="root-read")],
)


def _lookup_unavailable(*_args, **_kwargs):
    raise OperationalError("recording lookup timed out")


def _fail_gate_reads(failure, trace_store, monkeypatch):
    """Make the gate's reads fail from here on: the trace store's (the probe
    and the evidence read), the gate's read of the traces' root spans with
    their heavy columns only, or the recording lookup of whether the
    organization has a simulation run."""
    if failure == "lookup":
        monkeypatch.setattr(
            "simulate.utils.recording_visibility.organization_has_calls",
            _lookup_unavailable,
        )
    elif failure == "root_read":
        trace_store.root_failure = RuntimeError("trace store unavailable")
    else:
        trace_store.failure = RuntimeError("trace store unavailable")


def _assert_unavailable(response):
    """The answer the trace detail gives where its own evidence read or a
    recording lookup fails: 503, ``service_unavailable``, a retry wording,
    and nothing of the issue's traces."""
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = response.json()
    assert body["status"] is False
    assert body["type"] == "service_unavailable"
    assert body["code"] == "service_unavailable"
    assert body["detail"] == "Issue data is temporarily unavailable. Please retry."
    assert "://" not in response.content.decode()


# ---------------------------------------------------------------------------
# Signed-in issue page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_issue_detail_serves_a_withheld_trace_with_no_url(
    auth_client, make_issue, error_feed_licensed, level
):
    cluster = make_issue(level)

    read = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/")
    updated = auth_client.patch(
        f"/tracer/feed/issues/{cluster.cluster_id}/",
        {"status": FeedIssueStatus.ACKNOWLEDGED},
        format="json",
    )

    for response in (read, updated):
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert RECORDING_URL not in response.content.decode()
        _assert_detail_gated(response.json()["result"])


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_issue_overview_serves_a_withheld_trace_with_no_url(
    auth_client, make_issue, error_feed_licensed, level
):
    cluster = make_issue(level)

    response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert RECORDING_URL not in response.content.decode()
    _assert_overview_gated(response.json()["result"])


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_issue_traces_tab_serves_a_withheld_trace_with_no_url(
    auth_client, make_issue, error_feed_licensed, level
):
    cluster = make_issue(level)

    response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/traces/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert RECORDING_URL not in response.content.decode()
    _assert_rows_gated(response.json()["result"]["traces"])


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_issue_traces_tab_search_never_matches_withheld_url_text(
    auth_client, make_issue, error_feed_licensed, level
):
    """The search judges a row by its input with no URL at all, so it never
    finds a trace by text its row withholds: not by a part of the withheld
    recording URL, and not by a part of a URL the other row shows either.
    Text both rows show finds both, each still served as its gate decides."""
    cluster = make_issue(level)
    url = f"/tracer/feed/issues/{cluster.cluster_id}/traces/"

    def search(text):
        response = auth_client.get(url, {"search": text})
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert RECORDING_URL not in response.content.decode()
        return response.json()["result"]

    for withheld_text in ("recordings.example", "docs.example"):
        result = search(withheld_text)
        assert result["traces"] == []
        assert result["total"] == 0

    found = search("CALLER asked")
    assert found["total"] == 2
    assert {row["id"] for row in found["traces"]} == {CALL_TRACE, PLAIN_TRACE}
    _assert_rows_gated(found["traces"])


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_issue_traces_tab_search_bounds_and_blank(
    auth_client, make_issue, error_feed_licensed, level
):
    """A search past 200 characters is refused; a blank one is no search."""
    cluster = make_issue(level)
    url = f"/tracer/feed/issues/{cluster.cluster_id}/traces/"

    too_long = auth_client.get(url, {"search": "q" * 201})
    assert too_long.status_code == status.HTTP_400_BAD_REQUEST

    unsearched = auth_client.get(url)
    blank = auth_client.get(url, {"search": "   "})
    for response in (unsearched, blank):
        assert response.status_code == status.HTTP_200_OK, response.json()
    expected = unsearched.json()["result"]
    got = blank.json()["result"]
    assert got["total"] == expected["total"] == 2
    assert got["traces"] == expected["traces"]


@pytest.mark.parametrize(
    ("level", "link"),
    [
        # No simulation run; the root span holds a link that names no call of
        # the organization, nested in its attributes_extra only.
        (None, "extra"),
        # No simulation run; a child span carries a simulation mark in its
        # resource attributes only.
        (None, "resource"),
        # The link is held by a child span only: the evidence read decides.
        *((level, "child") for level in NO_RECORDING_LEVELS),
    ],
)
def test_a_trace_withheld_by_what_its_root_attributes_do_not_name_carries_no_url(
    api_client, auth_client, make_issue, error_feed_licensed, level, link
):
    cluster = make_issue(level, link)
    token = _share_issue(auth_client, cluster)

    detail = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/")
    overview = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/overview/")
    traces = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/traces/")
    shared = api_client.get(f"/tracer/shared/{token}/")

    for response in (detail, overview, traces, shared):
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert RECORDING_URL not in response.content.decode()
    _assert_detail_gated(detail.json()["result"])
    _assert_overview_gated(overview.json()["result"])
    _assert_rows_gated(traces.json()["result"]["traces"])
    data = shared.json()["data"]
    _assert_detail_gated(data["issue"])
    _assert_overview_gated(data["overview"])
    _assert_rows_gated(data["traces"]["traces"])


def _assert_working_preview_withheld(detail):
    """The passing trace's preview carries no URL, its text otherwise served;
    the representative preview is the withheld member's, with no URL."""
    success = detail["success_trace"]
    assert success["trace_id"] == WORKING_TRACE
    for field in ("input", "output"):
        assert "://" not in success[field], field
    assert success["input"].startswith("working input")
    assert success["output"].startswith("working output")
    representative = detail["representative_trace"]
    assert representative["trace_id"] == CALL_TRACE
    assert "://" not in json.dumps(representative)


def _assert_pass_reels_withheld(overview):
    """Every card's pass reel, read from the withheld passing trace, carries
    no URL, its text otherwise served; the card whose own trace links no call
    keeps the rest of what it serves."""
    cards = {card["id"]: card["evidence"] for card in overview["representative_traces"]}
    assert set(cards) == {CALL_TRACE, PLAIN_TRACE}
    for trace_id, evidence in cards.items():
        reel = evidence["pass_reel"]
        assert "://" not in json.dumps(reel), trace_id
        texts = [step["text"] for step in reel]
        assert len(texts) == 2, trace_id
        assert texts[0].startswith("working input"), trace_id
        assert texts[1].startswith("working output"), trace_id
    assert "://" not in json.dumps(cards[CALL_TRACE])
    kept = cards[PLAIN_TRACE]
    assert (kept["input"], kept["output"], kept["judge_reason"]) == (
        f"caller asked about {KEPT_URL}",
        f"agent answered with {KEPT_URL}",
        f"The reply quoted {KEPT_URL}",
    )
    assert [step["raw"] for step in kept["fail_reel"]] == [f"here it is: {KEPT_URL}"]


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_withheld_passing_trace_is_served_with_no_url_on_every_card(
    api_client, auth_client, make_issue, error_feed_licensed, level
):
    # The passing trace links the call as the representative member does: its
    # preview, and the pass reel of every card, the kept member's included,
    # are read from it.
    cluster = make_issue(level, working_linked=True)
    token = _share_issue(auth_client, cluster)

    detail = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/")
    overview = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/overview/")
    shared = api_client.get(f"/tracer/shared/{token}/")

    for response in (detail, overview, shared):
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert RECORDING_URL not in response.content.decode()
    data = shared.json()["data"]
    for issue in (detail.json()["result"], data["issue"]):
        _assert_working_preview_withheld(issue)
    for tab in (overview.json()["result"], data["overview"]):
        _assert_pass_reels_withheld(tab)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_highlighted_step_of_a_withheld_trace_carries_none_of_its_url(
    auth_client, make_issue, monkeypatch, error_feed_licensed, level
):
    # A highlight term inside the URLs' host splits each URL across the
    # segments of a highlighted step text.
    monkeypatch.setattr(feed, "_cluster_highlight_terms", _returning(["example"]))
    cluster = make_issue(level)

    response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert RECORDING_FILE not in response.content.decode()
    overview = response.json()["result"]
    _assert_overview_gated(overview)
    cards = {card["id"]: card["evidence"] for card in overview["representative_traces"]}
    [withheld_step] = cards[CALL_TRACE]["fail_reel"]
    assert withheld_step["text"].startswith("Agent quoted")
    # The kept trace's step is still highlighted.
    [kept_step] = cards[PLAIN_TRACE]["fail_reel"]
    assert {"t": "example", "hl": "error"} in kept_step["text"]


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("surface", ["issue page", "public link"])
def test_issue_rca_is_served_strict_whatever_traces_it_cites(
    api_client, auth_client, make_issue, error_feed_licensed, level, surface
):
    cluster = make_issue(level)
    token = _share_issue(auth_client, cluster)

    def read_issue():
        if surface == "public link":
            response = api_client.get(f"/tracer/shared/{token}/")
            assert response.status_code == status.HTTP_200_OK, response.json()
            return response.json()["data"]["issue"]
        response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/")
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()["result"]

    # Every trace it cites is kept, it cites none, or a trace it cites is
    # withheld: each time its synthesis, fix and trail carry no URL, the rest
    # of their text served, while the issue's previews are gated as before.
    for cited, url in (
        ([PLAIN_TRACE, WORKING_TRACE], KEPT_URL),
        ([], KEPT_URL),
        ([PLAIN_TRACE, CALL_TRACE], RECORDING_URL),
    ):
        _give_rca(cluster, cited, url)
        detail = read_issue()

        _assert_detail_gated(detail)
        rca = detail["rca"]
        if surface == "public link":
            trail = rca["trace"]
        else:
            assert "trace" not in rca
            trace_resp = auth_client.get(
                f"/tracer/feed/issues/{cluster.cluster_id}/rca-trace/"
            )
            assert trace_resp.status_code == status.HTTP_200_OK, trace_resp.json()
            trail = trace_resp.json()["result"]["trace"]
        _assert_rca_strict(rca, trail)
        assert rca["evidence_trace_ids"] == cited
        assert trail[1]["args"]["query"].startswith("calls quoting")
        assert trail[2]["result"]["excerpt"].startswith("agent answered with")
        assert trail[3]["synthesis"].startswith("The agent quotes")
        assert trail[3]["fix"].startswith("Stop quoting")


@PAGE_UNAVAILABLE_READS
@pytest.mark.parametrize("tab", ["", "overview/", "traces/"])
def test_issue_page_is_unavailable_when_the_gate_reaches_no_verdict(
    auth_client,
    make_issue,
    trace_store,
    monkeypatch,
    error_feed_licensed,
    tab,
    level,
    link,
    failure,
):
    cluster = make_issue(level, link)
    _fail_gate_reads(failure, trace_store, monkeypatch)

    response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/{tab}")

    _assert_unavailable(response)


@PAGE_UNAVAILABLE_READS
@pytest.mark.parametrize(
    "cited",
    [
        pytest.param([CALL_TRACE], id="cites-a-trace"),
        # The detail is read back where the organization is unknown: an RCA
        # that cites no trace is served in strict mode too.
        pytest.param([], id="cites-no-trace"),
    ],
)
def test_issue_update_is_answered_with_no_url_when_the_gate_reaches_no_verdict(
    auth_client,
    make_issue,
    trace_store,
    monkeypatch,
    error_feed_licensed,
    level,
    link,
    failure,
    cited,
):
    cluster = make_issue(level, link)
    _give_rca(cluster, cited, RECORDING_URL)
    _fail_gate_reads(failure, trace_store, monkeypatch)

    response = auth_client.patch(
        f"/tracer/feed/issues/{cluster.cluster_id}/",
        {"status": FeedIssueStatus.ACKNOWLEDGED},
        format="json",
    )

    # The update is saved before the detail is read back: it is answered as
    # saved, so a retry does not save it again, with every preview and the
    # RCA in strict mode.
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert "://" not in response.content.decode()
    detail = response.json()["result"]
    assert detail["row"]["status"] == FeedIssueStatus.ACKNOWLEDGED
    assert detail["representative_trace"]["trace_id"] == CALL_TRACE
    assert detail["success_trace"]["input"].startswith("working input")
    assert "trace" not in detail["rca"]
    trace_resp = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/rca-trace/")
    assert trace_resp.status_code == status.HTTP_200_OK, trace_resp.json()
    _assert_rca_strict(detail["rca"], trace_resp.json()["result"]["trace"])
    cluster.refresh_from_db()
    assert cluster.status == FeedIssueStatus.ACKNOWLEDGED


# ---------------------------------------------------------------------------
# Public issue share link (no sign-in)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_public_issue_link_serves_a_withheld_trace_with_no_url(
    api_client, auth_client, make_issue, error_feed_licensed, level
):
    cluster = make_issue(level)
    token = _share_issue(auth_client, cluster)

    resolved = api_client.get(f"/tracer/shared/{token}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    assert RECORDING_URL not in resolved.content.decode()
    data = resolved.json()["data"]
    _assert_detail_gated(data["issue"])
    _assert_overview_gated(data["overview"])
    _assert_rows_gated(data["traces"]["traces"])


@UNAVAILABLE_READS
def test_public_issue_link_serves_no_issue_data_when_the_gate_reaches_no_verdict(
    api_client,
    auth_client,
    make_issue,
    trace_store,
    monkeypatch,
    error_feed_licensed,
    level,
    link,
    failure,
):
    cluster = make_issue(level, link)
    token = _share_issue(auth_client, cluster)
    _fail_gate_reads(failure, trace_store, monkeypatch)

    resolved = api_client.get(f"/tracer/shared/{token}/")

    assert resolved.status_code == status.HTTP_404_NOT_FOUND
    assert "data" not in resolved.json()
    assert "://" not in resolved.content.decode()


# ---------------------------------------------------------------------------
# Omega step previews
# ---------------------------------------------------------------------------


@pytest.fixture
def omega_issue(observe_project, trace_store):
    """An Omega issue on the one trace of ``_saved_report``, whose finding's
    decisive attribution names ``ATTRIBUTED_SPAN``. Returns the issue and its
    trace id."""
    report = _saved_report(observe_project)
    report.grouping_status = TraceInvestigationGroupingStatus.COMPLETED
    report.save(update_fields=["grouping_status", "updated_at"])
    scope = TraceGroupingScope.objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
    )
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="E-OMEGA-RECORDINGS-1",
        error_type="investigation_finding",
        issue_group="Investigation findings",
        title="Incorrect refund amount",
    )
    TraceGroupingIssueState.objects.create(scope=scope, cluster=cluster)
    finding = report.findings.get(finding_id="finding-1")
    finding.cluster = cluster
    finding.save(update_fields=["cluster", "updated_at"])
    ErrorClusterTraces.objects.create(
        cluster=cluster, trace_id=report.trace_id, finding=finding
    )
    return cluster, str(report.trace_id)


def _decisive_step(reel):
    return next(step for step in reel if step["label"] == "DECISIVE")


def test_omega_step_previews_are_read_from_the_attributed_span(
    observe_project, omega_issue, trace_store
):
    cluster, trace_id = omega_issue
    trace_store.add_trace(observe_project, trace_id, {"input.value": "refund order"})
    trace_store.add_attributed_span(
        trace_id,
        {"input.value": "refund 100 to order 42", "output.value": "refunded 10"},
    )

    [card] = feed._fetch_representative_traces(
        cluster.cluster_id,
        str(cluster.project_id),
        limit=20,
        pass_reel=[],
        highlight_terms=[],
    )

    step = _decisive_step(card.evidence.fail_reel)
    assert step["span"] == ATTRIBUTED_SPAN
    assert step["operation"] == "issue_refund"
    assert (step["input_preview"], step["output_preview"]) == (
        "refund 100 to order 42",
        "refunded 10",
    )
    assert step["io_source"] == "recorded_span"


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_omega_step_previews_of_a_withheld_trace_carry_no_url(
    auth_client,
    observe_project,
    organization,
    workspace,
    omega_issue,
    trace_store,
    error_feed_licensed,
    level,
):
    cluster, trace_id = omega_issue
    call = linked_call(organization, workspace, level)
    trace_store.add_trace(
        observe_project,
        trace_id,
        {"input.value": "refund order", SIMULATION_MARK_KEY: str(call.id)},
    )
    trace_store.add_attributed_span(
        trace_id,
        {
            "input.value": f"refund using {RECORDING_URL}",
            "output.value": f"refunded after {RECORDING_URL}",
        },
    )

    response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert RECORDING_URL not in response.content.decode()
    [card] = response.json()["result"]["representative_traces"]
    step = _decisive_step(card["evidence"]["fail_reel"])
    # Read from the span, and served without its URL.
    assert step["input_preview"].startswith("refund using")
    assert step["output_preview"].startswith("refunded after")
    assert "://" not in json.dumps(step)


def test_omega_step_previews_are_withheld_by_the_attributed_spans_own_link(
    auth_client, observe_project, omega_issue, trace_store, error_feed_licensed
):
    # The organization has no simulation run and the trace's root span names
    # nothing: only the attributed span links a call, nested in its
    # attributes_extra, by an id that names no call of the organization.
    cluster, trace_id = omega_issue
    trace_store.add_trace(observe_project, trace_id, {"input.value": "refund order"})
    trace_store.add_attributed_span(
        trace_id,
        {
            "input.value": f"refund using {RECORDING_URL}",
            "output.value": f"refunded after {RECORDING_URL}",
        },
        extra=_nested_link(str(uuid.uuid4())),
    )

    response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert RECORDING_URL not in response.content.decode()
    [card] = response.json()["result"]["representative_traces"]
    step = _decisive_step(card["evidence"]["fail_reel"])
    assert step["input_preview"].startswith("refund using")
    assert "://" not in json.dumps(step)


def test_overview_is_unavailable_when_the_attributed_span_read_fails(
    api_client,
    auth_client,
    observe_project,
    omega_issue,
    trace_store,
    error_feed_licensed,
):
    # Only the attributed span links a call, nested in its attributes_extra:
    # where its read fails, the gate has no row of it, so no verdict is
    # reached.
    cluster, trace_id = omega_issue
    trace_store.add_trace(observe_project, trace_id, {"input.value": "refund order"})
    trace_store.add_attributed_span(
        trace_id,
        {
            "input.value": f"refund using {RECORDING_URL}",
            "output.value": f"refunded after {RECORDING_URL}",
        },
        extra=_nested_link(str(uuid.uuid4())),
    )
    token = _share_issue(auth_client, cluster)
    trace_store.span_failure = RuntimeError("trace store unavailable")

    page = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/overview/")
    shared = api_client.get(f"/tracer/shared/{token}/")

    _assert_unavailable(page)
    # The public link leaves the overview out, as it does any tab whose read
    # fails, and serves the rest of the issue.
    assert shared.status_code == status.HTTP_200_OK, shared.json()
    assert RECORDING_URL not in shared.content.decode()
    data = shared.json()["data"]
    assert data["issue"]["row"]["cluster_id"] == cluster.cluster_id
    assert data["overview"] is None


# ---------------------------------------------------------------------------
# Session judge reason
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "link"),
    [
        *((level, "root") for level in NO_RECORDING_LEVELS),
        # No simulation run: only the earlier trace's root span starts the
        # read, by a link that names no call of the organization, in its
        # attributes or nested in its attributes_extra only.
        (None, "root"),
        (None, "extra"),
    ],
)
def test_a_session_judge_reason_is_withheld_by_any_trace_of_the_session(
    auth_client,
    observe_project,
    organization,
    workspace,
    trace_store,
    monkeypatch,
    error_feed_licensed,
    level,
    link,
):
    """A session member's card shows the session's latest trace, and its
    judge reason is the session evaluation's, read across every trace of the
    session. Here an earlier trace of the session links the withheld call,
    and the latest links none."""
    monkeypatch.setattr(
        feed, "_fetch_pattern_summary", _returning(feed.PatternSummary())
    )
    if level is None:
        call_id = str(uuid.uuid4())
    else:
        call_id = str(linked_call(organization, workspace, level).id)
    now = timezone.now()
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="E-REC-SESSION-1",
        source=ClusterSource.SCANNER,
        error_type="tool_failure",
        issue_group="Tool Failures",
        title="Refund promised without a policy check",
        first_seen=now - timedelta(days=1),
        last_seen=now,
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_session_id=SESSION)
    early_attributes = {"input.value": f"caller asked about {RECORDING_URL}"}
    if link == "root":
        early_attributes[SIMULATION_MARK_KEY] = call_id
    trace_store.add_trace(
        observe_project,
        EARLY_TURN,
        early_attributes,
        extra=_nested_link(call_id) if link == "extra" else None,
    )
    trace_store.add_trace(
        observe_project,
        LATE_TURN,
        {"input.value": f"caller asked about {KEPT_URL}"},
        start=SPAN_START + timedelta(hours=1),
    )
    trace_store.sessions[SESSION] = [EARLY_TURN, LATE_TURN]
    EvalLogger.objects.create(
        trace_session_id=SESSION,
        custom_eval_config=_eval_config(observe_project),
        target_type=EvalTargetType.SESSION,
        output_float=0.2,
        eval_explanation=f"The caller heard {RECORDING_URL}",
        eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
    )

    response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert RECORDING_URL not in response.content.decode()
    [card] = response.json()["result"]["representative_traces"]
    assert card["id"] == LATE_TURN
    evidence = card["evidence"]
    assert evidence["judge_reason"].startswith("The caller heard")
    assert "://" not in evidence["judge_reason"]
    # The latest trace links no call: what the card shows of it is kept.
    assert evidence["input"] == f"caller asked about {KEPT_URL}"


# ---------------------------------------------------------------------------
# Trace detail's Error Feed annotation
# ---------------------------------------------------------------------------

# What the investigation of a trace states of it, each quoting a URL of the
# trace: the finding's statement and an attribution's explanation.
STATEMENT = f"The refund tool returned {RECORDING_URL}"
EXPLANATION = f"The agent read out {RECORDING_URL}"
# The note a trace's Postgres trace row holds in its metadata: a trace header
# built from the root span holds none.
TRACE_ROW_NOTE = "read from the trace row"


def _investigated_issue(project, trace_id):
    """An issue (``CLUSTER_ID``) of ``trace_id`` and the trace's current
    Omega investigation, whose finding states ``STATEMENT``. Its origin
    attribution, on the span ``origin``, explains nothing, so the statement
    is served there; its symptom attribution, on the span ``root``, explains
    ``EXPLANATION``."""
    now = timezone.now()
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=CLUSTER_ID,
        source=ClusterSource.SCANNER,
        error_type="tool_failure",
        issue_group="Tool Failures",
        title="Refund tool call failed",
        first_seen=now - timedelta(days=1),
        last_seen=now,
    )
    job = TraceInvestigationJob.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        trace_id=trace_id,
        not_before=now,
    )
    attempt = TraceInvestigationAttempt.no_workspace_objects.create(
        job=job,
        generation=1,
        worker_id="worker-detail-1",
        engine_version="omega-ef-v20.9",
        lease_token_digest="0" * 64,
        lease_expires_at=now,
        read_cutoff=now,
        memory_snapshot_id="mem-detail-1",
        memory_digest="sha256:" + "0" * 64,
    )
    report = TraceInvestigationReport.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        trace_id=trace_id,
        source=TraceInvestigationSource.OMEGA,
        job=job,
        attempt=attempt,
        idempotency_key=f"inv:{trace_id}:1",
        contract_version="omega-investigation/v1",
        execution_status="completed",
        outcome="failure",
        coverage_scope="full_trace",
        observed_span_count=2,
        read_complete=True,
        future_arrivals_known=False,
        model_calls=1,
        input_tokens=10,
        output_tokens=10,
        cost_status="settled",
        grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
        is_current=True,
        recorded_at=now,
        evidence_digest="sha256:" + "1" * 64,
        result_digest="sha256:" + "2" * 64,
    )
    finding = TraceInvestigationFinding.no_workspace_objects.create(
        id=uuid.uuid4(),
        report=report,
        finding_id="F1",
        ordinal=0,
        kind="tool_call_failure",
        statement=STATEMENT,
        recovery="unrecovered",
        cluster=cluster,
    )
    for role, span_id, explanation in (
        ("origin", "origin", ""),
        ("symptom", "root", EXPLANATION),
    ):
        TraceInvestigationAttribution.no_workspace_objects.create(
            finding=finding,
            role=role,
            status="supported",
            span_id=span_id,
            explanation=explanation,
        )
    ErrorClusterTraces.objects.create(
        cluster=cluster, trace_id=trace_id, finding=finding
    )
    return cluster


@pytest.fixture
def investigated_trace(observe_project, organization, workspace, monkeypatch):
    """``investigated_trace(level, trace_row=False)``: a trace whose root span
    (``root``) links a simulation call whose run is kept at artifact level
    ``level``, with one child span (``origin``), as the trace detail reads it
    (stood in for), and its issue (``_investigated_issue``). With
    ``trace_row``, the trace also has a Postgres trace row, whose metadata
    holds ``TRACE_ROW_NOTE``. Returns the trace id and the issue."""
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: object(),
    )

    def make(level, trace_row=False):
        trace_id = str(uuid.uuid4())
        if trace_row:
            Trace.objects.create(
                id=trace_id,
                project=observe_project,
                name="call",
                metadata={"note": TRACE_ROW_NOTE},
            )
        call = linked_call(organization, workspace, level)
        root = span_row(
            observe_project,
            {SIMULATION_MARK_KEY: str(call.id)},
            span_id="root",
            trace_id=trace_id,
        )
        origin = span_row(
            observe_project,
            {"tool.name": "issue_refund"},
            span_id="origin",
            trace_id=trace_id,
            parent="root",
        )
        read = trace_detail_reads.TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root, origin),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
        )
        monkeypatch.setattr(trace_detail_reads, "read_trace_detail", _returning(read))
        return trace_id, _investigated_issue(observe_project, trace_id)

    return make


def _error_feed_of(detail):
    """The ``error_feed`` annotation of each span of a trace detail, by span
    id."""
    [root] = detail["observation_spans"]
    return {
        entry["observation_span"]["id"]: entry["observation_span"]["error_feed"]
        for entry in (root, *root["children"])
        if "error_feed" in entry["observation_span"]
    }


@pytest.mark.parametrize("trace_row", [False, True], ids=["no_trace_row", "trace_row"])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_error_feed_annotation_of_a_withheld_trace_carries_no_url(
    api_client,
    auth_client,
    investigated_trace,
    trace_store,
    error_feed_licensed,
    level,
    trace_row,
):
    # The annotation is withheld whether the trace header is read from a
    # Postgres trace row or built from the root span.
    trace_id, cluster = investigated_trace(level, trace_row=trace_row)
    token = _share_issue(auth_client, cluster)

    detail = auth_client.get(f"/tracer/trace/{trace_id}/")
    shared = api_client.get(f"/tracer/shared/{token}/traces/{trace_id}/")

    for response in (detail, shared):
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert RECORDING_URL not in response.content.decode()
        result = response.json()["result"]
        if trace_row:
            # The header served is the trace row's, as withheld.
            assert result["trace"]["metadata"]["note"] == TRACE_ROW_NOTE
        annotations = _error_feed_of(result)
        assert set(annotations) == {"root", "origin"}
        assert "://" not in json.dumps(annotations)
        # The rest of the annotation is served.
        origin, root = annotations["origin"], annotations["root"]
        assert (origin["step"], origin["role"]) == (2, "origin_span")
        assert origin["headline"].startswith("The refund tool returned")
        assert origin["clean_error_message"].startswith("The refund tool returned")
        assert (root["step"], root["role"]) == (1, "symptom_span")
        assert root["headline"].startswith("The agent read out")
        assert root["clean_error_title"] == "Refund tool call failed"


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_the_error_feed_annotation_of_a_kept_trace_is_served_as_stored(
    api_client,
    auth_client,
    investigated_trace,
    trace_store,
    error_feed_licensed,
    level,
):
    trace_id, cluster = investigated_trace(level)
    token = _share_issue(auth_client, cluster)

    detail = auth_client.get(f"/tracer/trace/{trace_id}/")
    shared = api_client.get(f"/tracer/shared/{token}/traces/{trace_id}/")

    for response in (detail, shared):
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert _error_feed_of(response.json()["result"]) == {
            "root": {
                "step": 1,
                "role": "symptom_span",
                "alias": "S0",
                "headline": EXPLANATION,
                "clean_error_title": "Refund tool call failed",
                "clean_error_message": EXPLANATION,
            },
            "origin": {
                "step": 2,
                "role": "origin_span",
                "alias": "S1",
                "headline": STATEMENT,
                "clean_error_title": "Refund tool call failed",
                "clean_error_message": STATEMENT,
            },
        }


def test_the_error_feed_annotation_is_not_served_where_the_level_lookup_fails(
    api_client,
    auth_client,
    investigated_trace,
    trace_store,
    monkeypatch,
    error_feed_licensed,
):
    # The run keeps its recordings, but its level cannot be read.
    trace_id, cluster = investigated_trace(RECORDING_LEVELS[-1])
    token = _share_issue(auth_client, cluster)
    for name in ("harness_artifact_level", "harness_artifact_levels"):
        monkeypatch.setattr(
            f"simulate.services.harness_evals.{name}", _lookup_unavailable
        )

    detail = auth_client.get(f"/tracer/trace/{trace_id}/")
    shared = api_client.get(f"/tracer/shared/{token}/traces/{trace_id}/")

    # The trace detail answers its failed lookup unavailable; the public link
    # answers it as any read it cannot complete.
    assert detail.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = detail.json()
    assert body["code"] == "service_unavailable"
    assert body["detail"] == "Trace details are temporarily unavailable. Please retry."
    assert shared.status_code == status.HTTP_404_NOT_FOUND
    for response in (detail, shared):
        served = response.content.decode()
        assert "The refund tool returned" not in served
        assert "The agent read out" not in served
        assert "://" not in served
