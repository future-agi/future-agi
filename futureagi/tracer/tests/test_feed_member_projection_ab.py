"""Isolated historical A/B on a common PostgreSQL apparatus, not endpoint timing."""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from statistics import median
from uuid import uuid4

import pytest
from django.db import connections

from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.trace_error_analysis import ErrorClusterTraces, TraceErrorGroup
from tracer.models.trace_grouping import TraceGroupingIssueState, TraceGroupingScope
from tracer.models.trace_investigation import (
    TraceInvestigationAttempt,
    TraceInvestigationFinding,
    TraceInvestigationJob,
    TraceInvestigationReport,
)
from tracer.tests._feed_member_ab import (
    HASHES,
    PINS,
    PairMismatch,
    RecordingReader,
    load_arms,
    observe,
)

pytestmark = pytest.mark.django_db(databases=["default", "default_direct"])
ORDER = ("AB", "BA", "BA", "AB", "BA", "AB", "AB", "BA")


def _require_test_db():
    for alias in ("default", "default_direct"):
        db = connections[alias]
        cfg = db.settings_dict
        if not (
            db.vendor == "postgresql"
            and cfg["HOST"] in {"127.0.0.1", "localhost", "::1"}
            and str(cfg["PORT"]) == "15432"
            and cfg["NAME"] == "test_tfc_test"
        ):
            raise AssertionError(f"unexpected test database target: {alias}")
    # Django's active test mirror shares the default connection settings;
    # its TEST.MIRROR declaration has already been replaced during setup.
    if (
        connections["default_direct"].settings_dict
        is not connections["default"].settings_dict
    ):
        raise AssertionError("expected active default_direct test mirror")


def _issue(project, public_id, **fields):
    return TraceErrorGroup.objects.create(
        project=project, cluster_id=public_id, error_type="synthetic", **fields
    )


def _seed(project, n, k):
    """One completed job/attempt/current report per trace, one finding per occurrence."""
    tenant = {
        "project": project,
        "organization_id": project.organization_id,
        "workspace_id": project.workspace_id,
    }
    scope = TraceGroupingScope.objects.create(**tenant)
    issue = _issue(project, "AB-OMEGA")
    TraceGroupingIssueState.objects.create(scope=scope, cluster=issue)
    traces = [uuid4() for _ in range(k)]
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    completed = cutoff + timedelta(seconds=1)
    jobs = [
        TraceInvestigationJob(
            **tenant,
            trace_id=t,
            root_span_id=f"{i:016x}",
            root_end_time=cutoff,
            generation=1,
            state="completed",
            not_before=cutoff,
        )
        for i, t in enumerate(traces, start=1)
    ]
    TraceInvestigationJob.no_workspace_objects.bulk_create(jobs)
    attempts = [
        TraceInvestigationAttempt(
            job=job,
            generation=1,
            worker_id="synthetic",
            engine_version="omega-v1",
            status="completed",
            lease_token_digest="d" * 64,
            lease_expires_at=cutoff + timedelta(minutes=5),
            read_cutoff=cutoff,
            memory_snapshot_id="synthetic",
            memory_digest="sha256:" + "a" * 64,
            completed_at=completed,
        )
        for job in jobs
    ]
    TraceInvestigationAttempt.no_workspace_objects.bulk_create(attempts)
    reports = [
        TraceInvestigationReport(
            **tenant,
            trace_id=job.trace_id,
            source="omega",
            recorded_at=completed,
            is_current=True,
            has_issues=True,
            job=job,
            attempt=attempt,
            idempotency_key=f"ab-{job.pk}",
            result_digest="sha256:" + "b" * 64,
            contract_version="omega-investigation/v1",
            evidence_digest="sha256:" + "c" * 64,
            execution_status="completed",
            outcome="failure",
            coverage_scope="synthetic",
            observed_span_count=1,
            read_complete=True,
            future_arrivals_known=False,
            model_calls=0,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0,
            cost_status="complete",
            grouping_status="completed",
        )
        for job, attempt in zip(jobs, attempts, strict=True)
    ]
    TraceInvestigationReport.no_workspace_objects.bulk_create(reports)
    for job, report in zip(jobs, reports, strict=True):
        job.current_report_id = report.pk
    TraceInvestigationJob.no_workspace_objects.bulk_update(
        jobs, ["current_report"], batch_size=200
    )
    findings = [
        TraceInvestigationFinding(
            id=uuid4(),
            report=reports[i % k],
            finding_id=f"finding-{i}",
            ordinal=i // k,
            statement="Synthetic finding",
            cluster=issue,
        )
        for i in range(n)
    ]
    TraceInvestigationFinding.no_workspace_objects.bulk_create(findings)
    members = [
        ErrorClusterTraces(
            cluster=issue, trace_id=f.report.trace_id, finding=f, occurred_at=completed
        )
        for f in findings
    ]
    ErrorClusterTraces.no_workspace_objects.bulk_create(members)
    return issue, traces


def _controls(run, project, omega, trace, verdicts):
    """Only the smallest case runs these, after its last sample; no control times."""
    p, t = str(project.pk), str(trace)
    fan = _issue(project, "AB-FAN")
    convo = _issue(project, "AB-SESSION", source="eval", eval_target_type="session")
    sid, t1, t2 = uuid4(), str(uuid4()), str(uuid4())
    direct_session = str(uuid4())  # The direct trace is not a third turn of sid.
    ev = EvalLogger.objects.create(
        target_type="session", trace_session_id=sid, output_bool=False
    )
    ErrorClusterTraces.objects.bulk_create(
        [
            ErrorClusterTraces(cluster=omega, trace_id=uuid4()),  # Ineligible.
            ErrorClusterTraces(cluster=fan, trace_id=trace),
            ErrorClusterTraces(cluster=convo, trace_session_id=sid),
            ErrorClusterTraces(cluster=convo, eval_logger=ev),  # Provenance only.
        ]
    )
    left = Counter(
        [
            (trace, None, omega.pk, project.pk),
            (trace, None, fan.pk, project.pk),
            (None, sid, convo.pk, project.pk),
            (None, None, convo.pk, project.pk),
        ]
    )
    sibling = Project.objects.create(
        name="Projection sibling",
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        trace_type="observe",
        model_type=project.model_type,
    )
    collision = _issue(sibling, "AB-OMEGA")  # Same public issue and trace IDs.
    diagonal = _issue(sibling, "AB-DIAGONAL")
    other = uuid4()
    ErrorClusterTraces.objects.bulk_create(
        [
            ErrorClusterTraces(cluster=collision, trace_id=trace),
            ErrorClusterTraces(cluster=diagonal, trace_id=other),
        ]
    )
    q, v = str(sibling.pk), str(other)
    for arm in ("A", "B"):
        singleton = observe(
            run,
            arm,
            [omega, fan, convo],
            RecordingReader(
                {(p, t): {"l"}, (p, t1): {"first", "both"}, (p, t2): {"last", "both"}},
                {(p, t): direct_session},
                {(p, str(sid)): [t1, t2]},
            ),
            left,
            (
                {str(omega.pk): 1, str(fan.pk): 1, str(convo.pk): 3},
                {str(omega.pk): 1, str(fan.pk): 1, str(convo.pk): 1},
            ),
            timed=False,
        )
        sibling_only = observe(
            run,
            arm,
            [collision],
            RecordingReader({(q, t): {"r1", "r2"}}, {(q, t): direct_session}),
            Counter([(trace, None, collision.pk, sibling.pk)]),
            ({str(collision.pk): 2}, {str(collision.pk): 1}),
            timed=False,
        )
        # The historical user reader takes independent IN lists. The adapter
        # must not intersect their product with the seed and return a fake pass.
        allowed = {(p, t), (q, v)}
        reader = RecordingReader(dict.fromkeys(allowed, {"unused"}), {})
        with pytest.raises(PairMismatch) as rejected:
            run(arm, [omega, diagonal], reader)
        mismatch = rejected.value
        assert mismatch.method == "users" and mismatch.expected == allowed
        assert mismatch.actual == allowed | {(p, v), (q, t)}
        assert reader.calls == {"users": 1}  # No answer; sessions not reached.
        verdicts[arm] = {
            "single_project_logical_calls": singleton["logical_calls"],
            "sibling_logical_calls": sibling_only["logical_calls"],
            "mixed_projects": "detected_historical_cartesian_overread",
            "method": mismatch.method,
            "requested_pairs": len(mismatch.actual),
            "allowed_pairs": len(allowed),
        }


@pytest.mark.parametrize(
    "n,k",
    [(1, 1), (1001, 1), (1001, 1001)],
    ids=["1f1t", "1001f1t", "1001f1001t"],
)
def test_feed_member_projection_ab(n, k, request, record_property):
    receipt = {
        "experiment": "isolated_change_pg_membership_projection_v1",
        "apparatus_base": "4feded6120283eb6448c0b9f7caf91a8f68500b0",
        "pins": PINS,
        "sha256": HASHES,
        "findings": n,
        "traces": k,
        "units": "ns",
        "expected_pairs": 8,
        "completed_pairs": 0,
        "status": "incomplete",
        "warmups": {"A": 0, "B": 0},
        "pairs": [],
        "controls": {} if n == 1 else "see 1f1t",
    }
    try:
        receipt["stage"] = "apparatus"
        _require_test_db()
        run = load_arms()
        receipt["stage"] = "seed"
        # Resolve the ordinary Django fixture only AFTER guarding its write target.
        project = request.getfixturevalue("observe_project")
        issue, traces = _seed(project, n, k)
        oracle = Counter({(t, None, issue.pk, project.pk): n // k for t in traces})
        assert sum(oracle.values()) == n and len(oracle) == k
        pairs = [(str(project.pk), str(t)) for t in traces]
        users = {pair: {"shared", f"user-{i}"} for i, pair in enumerate(pairs)}
        sessions = {pair: f"session-{i}" for i, pair in enumerate(pairs)}
        counts = ({str(issue.pk): k + 1}, {str(issue.pk): k})
        receipt["expected_counts"] = {"users": k + 1, "sessions": k}

        def sample(arm):
            reader = RecordingReader(users, sessions)
            return observe(run, arm, [issue], reader, oracle, counts, timed=True)

        for arm in "ABBA":
            receipt["stage"] = f"warmup/{arm}"
            sample(arm)
            receipt["warmups"][arm] += 1
        for i, order in enumerate(ORDER, start=1):
            pair = {"order": order}
            receipt["pairs"].append(pair)
            for arm in order:
                receipt["stage"] = f"pair/{i}/{arm}"
                pair[arm] = sample(arm)
            pair["a_minus_b_ns"] = pair["A"]["total_ns"] - pair["B"]["total_ns"]
            receipt["completed_pairs"] += 1
        assert receipt["warmups"] == {"A": 2, "B": 2}
        assert receipt["completed_pairs"] == receipt["expected_pairs"]
        assert Counter(pair["order"] for pair in receipt["pairs"]) == {"AB": 4, "BA": 4}
        receipt["median_a_minus_b_ns"] = median(
            pair["a_minus_b_ns"] for pair in receipt["pairs"]
        )
        if n == 1:
            receipt["stage"] = "untimed_controls"
            _controls(run, project, issue, traces[0], receipt["controls"])
        receipt.update(stage="finished", status="complete")
    except BaseException as exc:
        # Retain validated samples and point to the original JUnit traceback;
        # never serialize DB exception payloads or convert a failure into a pass.
        receipt.update(status="error", error=type(exc).__name__)
        raise
    finally:
        record_property(
            "feed_member_projection_ab", json.dumps(receipt, separators=(",", ":"))
        )
