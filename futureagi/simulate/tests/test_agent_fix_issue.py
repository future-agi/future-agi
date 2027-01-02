"""Run Epoch from an Error Feed issue: the sample of the issue's traces, the job from
them to a running epoch, the review stop, and the links between the issue, its imports
and its epochs.

The chain runs on a real environment with its real suite: the drafts join it with
``add_to_suite``, the baseline is a real selected run, and the epoch starts through the
real ``launch_fix_run``. The builder's drafting turn and Temporal are faked at their
boundary; ClickHouse is a stand-in reader.
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, local
from unittest.mock import DEFAULT, MagicMock, patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Organization, Workspace
from integrations.services import github_app
from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentFixCandidate,
    AgentFixIssueJob,
    AgentFixRun,
    EvidenceImport,
    EvidenceImportCase,
    HarnessAgentVersionRuntime,
    HarnessSuiteMember,
    HostedHarnessConversation,
    HostedHarnessJob,
    RunTest,
    TestExecution,
)
from simulate.pydantic_schemas.agent_fix import VARIATIONS_PER_CASE
from simulate.pydantic_schemas.agent_fix_issue import (
    SAMPLE_ALTERNATES,
    SAMPLE_PICKS,
    SAMPLE_POOL,
    IssueJobPhase,
    IssueLaunch,
)
from simulate.selectors import agent_fix_issue as reads
from simulate.selectors.agent_fix import (
    launch_blocker,
    launch_options,
    variations_blocker,
)
from simulate.services import agent_fix_issue as jobs
from simulate.services import harness_usage
from simulate.services.evidence_drafts import (
    _proposal,
    scenario_key_for,
    start_next_batch,
)
from simulate.services.evidence_import import (
    ErrorFeedPick,
    create_error_feed_import,
    create_evidence_import,
)
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import suite_documents
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_conversation import ensure_conversation
from simulate.services.phone_telephony import PLATFORM_TELEPHONY_PAUSED
from simulate.tests.harness_validation import prove_pair
from simulate.tests.test_agent_fix_api import BASE as RUNS
from simulate.tests.test_agent_fix_api import _connect_github, _out_of_credits
from simulate.tests.test_agent_fix_api import entitled as entitled
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _fix_run,
    _github_lists,
    _listing,
    _locked_version,
    _pin_github,
    _receipts,
    _run,
    _tree,
)
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_agent_versions import _environment
from simulate.tests.test_harness_amend_archive import NAMES
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_record import _authoring
from simulate.tests.test_hosted_harness_channels import _payload
from simulate.tests.test_platform_telephony_pause import _with_connector
from tfc.middleware.workspace_context import workspace_context
from tracer.models.project import Project
from tracer.models.trace_error_analysis import ErrorClusterTraces, TraceErrorGroup
from tracer.queries.grouping_redirect import (
    MAX_ISSUE_REDIRECT_EDGES,
    resolve_issue_redirect,
)
from tracer.services.clickhouse.v2.span_reader import TraceUnit
from tracer.tests.test_observe_evidence import _root

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]

ISSUES = "/simulate/api/agent-fix-issues"
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
LAUNCH = IssueLaunch(surfaces=["prompt"], budget_credits=500, max_minutes=30)


@pytest.fixture(autouse=True)
def issues_entitled():
    with patch("simulate.views.agent_fix_issue.check_ee_feature") as gate:
        yield gate


@pytest.fixture(autouse=True)
def boundaries():
    """The builder's drafting turn, the baseline's dispatch and the job's workflow."""
    service = "simulate.services.agent_fix_issue"
    with (
        patch(f"{service}.start_drafting") as drafting,
        patch(f"{service}.dispatch_run") as dispatch,
        patch(f"{service}.start_agent_fix_issue_workflow") as workflow,
        patch(f"{service}.cancel_hosted_harness_gateway_workflow") as cancel,
    ):
        yield MagicMock(
            drafting=drafting, dispatch=dispatch, workflow=workflow, cancel=cancel
        )


@pytest.fixture
def project(environment):
    return Project.objects.create(
        name="Support agent",
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _issue(project, cluster_id="S-REFUND-1", **fields):
    return TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        error_type="investigation_finding",
        title="Refund quoted twice",
        **fields,
    )


@pytest.fixture
def issue(project):
    return _issue(project)


def _members(issue, count=None, *, traces=None, sessions=False):
    """Members of ``issue``, the newest first in the order given."""
    ids = traces or [str(uuid.uuid4()) for _ in range(count)]
    column = "trace_session_id" if sessions else "trace_id"
    ErrorClusterTraces.objects.bulk_create(
        [ErrorClusterTraces(cluster=issue, **{column: one}) for one in ids]
    )
    for age, one in enumerate(ids):
        ErrorClusterTraces.objects.filter(cluster=issue, **{column: one}).update(
            created_at=T0 - timedelta(minutes=age)
        )
    return ids


_NOUNS = (
    "apple", "bread", "chair", "door", "egg", "fork", "glass", "hat",
    "ink", "jar", "kite", "lamp", "map", "nut", "oar", "pen",
)  # fmt: skip


def _said_by(trace):
    """A request of its own for ``trace``, in plain nouns: redaction may read a raw
    id as a phone number, name or place, and two inputs redacted alike would then
    fingerprint as one conversation."""
    return "Refund order " + " ".join(_NOUNS[int(c, 16)] for c in trace[:8])


def _roots(by_trace, *, said=None):
    """A stand-in ClickHouse reader whose roots are ``{trace: (type, session)}``: the
    sample reads their units, and an import reads each one as a trace with an
    exchange of its own, or the same ``said`` for every trace."""
    reader = MagicMock()
    reader.__enter__ = MagicMock(return_value=reader)
    reader.__exit__ = MagicMock(return_value=False)
    reader.trace_units.side_effect = lambda ids, project_id: {
        one: TraceUnit(
            observation_type=by_trace[one][0],
            session_id=by_trace[one][1],
            start_time=T0,
        )
        for one in ids
        if one in by_trace
    }
    reader.roots_by_trace_ids.side_effect = lambda ids, **_: [
        _root(
            one,
            kind=by_trace[one][0],
            input=said or _said_by(one),
            output="Refunded twice.",
        )
        for one in ids
        if one in by_trace
    ]
    reader.activity_by_trace_ids.return_value = []
    reader.trace_ids_for_span_ids.return_value = {}
    return patch("tracer.services.clickhouse.v2.get_reader", return_value=reader)


def _sdk(traces):
    return dict.fromkeys(traces, ("chain", None))


def _watch_reads(reader, queries):
    """Note, at each read of the stand-in reader's trace roots, whether the
    environment's row had been locked by then; the notes, in the order of reads.
    ``queries`` must capture from a point where the test holds no such lock."""
    fetch = reader.return_value.roots_by_trace_ids
    read = fetch.side_effect
    locked_at_read = []

    def traced(*args, **kwargs):
        locked_at_read.append(
            any(
                "FOR UPDATE" in query["sql"]
                and HostedHarnessJob._meta.db_table in query["sql"]
                for query in queries.captured_queries
            )
        )
        return read(*args, **kwargs)

    fetch.side_effect = traced
    return locked_at_read


def _import_traces(environment, issue, user, traces):
    """The import a person makes of ``traces`` of ``issue``'s project."""
    return create_evidence_import(
        environment=environment,
        project=issue.project,
        source_kind="trace",
        source_ids=traces,
        user=user,
    )[0]


def _import(
    environment, issue, source_ids, *, project=None, kind="trace", status="pending"
):
    """An Observe import of ``environment``; one of ``issue`` unless it is None."""
    made = EvidenceImport.objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        project=project or issue.project,
        source_issue=issue,
        source_kind=kind,
    )
    EvidenceImportCase.objects.bulk_create(
        [
            EvidenceImportCase(
                evidence_import=made, position=n, source_id=one, status=status
            )
            for n, one in enumerate(source_ids)
        ]
    )
    return made


def _drafted(environment, case):
    """The builder's draft of ``case``, kept as ``_settle`` keeps it: its scenario
    folder under the case's own key, made on the environment as it is."""
    key = scenario_key_for(case)
    suite = archives.split_authoring(
        archives.read_archive(_authoring([*NAMES[:2], key]))
    ).suite
    document = next(one for one in suite_documents(suite) if one.get("name") == key)
    proposal = _proposal(suite, document, key)
    object_key = archives.suite_key(
        environment.organization_id, environment.id, proposal
    )
    archives.put_archive(object_key, proposal)
    EvidenceImportCase.objects.filter(id=case.id).update(
        status="drafted",
        scenario_key=key,
        scenario_name=key,
        proposal_object_key=object_key,
        environment_hash=environment.environment_version.hash,
    )
    case.refresh_from_db()
    return case


def _job(environment, evidence_import, **fields):
    return AgentFixIssueJob.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        evidence_import=evidence_import,
        **fields,
    )


def _mine(environment):
    """The caller's environments: the one it works in."""
    return HostedHarnessJob.no_workspace_objects.filter(id=environment.id)


def _kept(job):
    """Every case of the job's import, as Run Epoch keeps them."""
    return [str(one) for one in job.evidence_import.cases.values_list("id", flat=True)]


def _in_review(environment, issue, user, *, drafts=1):
    """A job whose cases the builder drafted, waiting for review; the first case."""
    made = _import(environment, issue, [str(uuid.uuid4()) for _ in range(drafts)])
    cases = [_drafted(environment, case) for case in made.cases.order_by("position")]
    return _job(environment, made, created_by=user), cases[0]


def _merged_four_times(issue):
    """``issue`` merged four times over (A->B->C->D->E): each merge points only the
    issue it retires at the next one, as publishing does. The live issue, E."""
    chain = [issue, *(_issue(issue.project, f"S-REFUND-{n}") for n in range(2, 6))]
    for retired, into in zip(chain[:-1], chain[1:], strict=True):
        TraceErrorGroup.all_objects.filter(id=retired.id).update(
            deleted=True, redirect_to=into
        )
    issue.refresh_from_db()
    return chain[-1]


def _merged_chain(project, edges, name="S-CHAIN"):
    """An issue of ``project`` merged ``edges`` times over: each merge points only the
    issue it retires at the next one, as publishing does. The issues in merge order,
    the first one merged first and the live one last."""
    chain = [_issue(project, f"{name}-{edges}")]
    for n in reversed(range(edges)):
        chain.insert(
            0, _issue(project, f"{name}-{n}", deleted=True, redirect_to=chain[0])
        )
    return chain


def _forward(issue):
    """The cluster id of the live issue ``issue``'s merges redirect to in its own
    project; None when they name none."""
    found = resolve_issue_redirect(issue.cluster_id, [str(issue.project_id)])
    return None if found is None else found["resolved_cluster_id"]


@pytest.fixture
def other_project(environment):
    return Project.objects.create(
        name="Billing agent",
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


# Another import's case of ``pick`` that no longer drafts or reviews it.


def _in_another_environment(environment, issue, pick, *, user, workspace):
    other, _ = create_hosted_job(
        user.organization, _payload(), idempotency_key="other", workspace=workspace
    )
    _import(other, None, [pick], project=issue.project)


def _in_a_deleted_import(environment, issue, pick, **_):
    EvidenceImport.objects.filter(
        id=_import(environment, None, [pick], project=issue.project).id
    ).update(deleted=True)


def _discarded(environment, issue, pick, **_):
    _import(environment, None, [pick], project=issue.project, status="discarded")


def _added_and_gone_from_the_suite(environment, issue, pick, **_):
    added = _import(environment, None, [pick], project=issue.project, status="added")
    # The scenario it was added as is no longer in the suite.
    added.cases.update(scenario_key="removed-since")
    return added.cases.get()


def _a_repeat(environment, issue, pick, **_):
    # A repeat of an added case of another source, which is not picked.
    original = _added_and_gone_from_the_suite(environment, issue, str(uuid.uuid4()))
    _import(environment, None, [pick], project=issue.project, status="duplicate")
    EvidenceImportCase.objects.filter(source_id=pick).update(duplicate_of=original)


def _a_stale_draft(environment, issue, pick, **_):
    made = _import(environment, None, [pick], project=issue.project)
    EvidenceImportCase.objects.filter(evidence_import=made).update(
        status="drafted", environment_hash="older"
    )


class TestSample:
    def test_a_large_issue_gives_twelve_picks_from_a_bounded_read(
        self, issue, environment, django_assert_max_num_queries
    ):
        traces = _members(issue, 5000)

        with _roots(_sdk(traces)) as reader, django_assert_max_num_queries(6):
            sample = reads.issue_sample(issue, environment)

        assert (len(sample.picks), len(sample.alternates)) == (
            SAMPLE_PICKS,
            SAMPLE_ALTERNATES,
        )
        # The newest members, each read once: never all 5,000.
        [asked] = [
            call.args[0] for call in reader.return_value.trace_units.call_args_list
        ]
        assert asked == traces[:SAMPLE_POOL]
        assert [one.member_id for one in sample.picks] == traces[:SAMPLE_PICKS]
        assert {(one.unit, one.reason) for one in sample.picks} == {("trace", "recent")}

    def test_the_same_issue_state_gives_the_same_picks(self, issue, environment):
        traces = _members(issue, 40)

        with _roots(_sdk(traces)):
            first = reads.issue_sample(issue, environment)
            second = reads.issue_sample(issue, environment)

        assert first == second

    def test_one_pick_per_session_and_one_unit(self, issue, environment):
        a, a_again, call, b = _members(issue, 4)
        session_a, session_b = str(uuid.uuid4()), str(uuid.uuid4())

        with _roots(
            {
                a: ("chain", session_a),
                a_again: ("chain", session_a),
                call: ("conversation", None),
                b: ("chain", session_b),
            }
        ):
            sample = reads.issue_sample(issue, environment)

        assert sample.unit == "session"
        assert [(one.member_id, one.source_id) for one in sample.picks] == [
            (a, session_a),
            (b, session_b),
        ]

    def test_traces_the_root_cause_analysis_cited_come_first(self, issue, environment):
        newest, *rest, oldest = _members(issue, 5)
        TraceErrorGroup.objects.filter(id=issue.id).update(
            rca_evidence_trace_ids=[oldest, str(uuid.uuid4())]
        )
        issue.refresh_from_db()

        with _roots(_sdk([newest, *rest, oldest])):
            sample = reads.issue_sample(issue, environment)

        assert [(one.member_id, one.reason) for one in sample.picks[:2]] == [
            (oldest, "cited"),
            (newest, "recent"),
        ]

    def test_a_source_another_import_still_reviews_is_left_out(
        self, issue, environment
    ):
        kept, reviewed = _members(issue, 2)
        _import(environment, None, [reviewed], project=issue.project)

        with _roots(_sdk([kept, reviewed])):
            sample = reads.issue_sample(issue, environment)

        assert [one.member_id for one in sample.picks] == [kept]

    def test_an_issue_of_sessions_picks_its_sessions_without_a_read(
        self, project, environment
    ):
        issue = _issue(project, "E-SESSIONS-1", eval_target_type="session")
        sessions = _members(issue, 3, sessions=True)

        with _roots({}) as reader:
            sample = reads.issue_sample(issue, environment)

        assert [(one.unit, one.source_id) for one in sample.picks] == [
            ("session", one) for one in sessions
        ]
        reader.return_value.trace_units.assert_not_called()

    def test_sources_in_review_scopes_to_issue_candidates(self, issue, environment):
        kept, reviewed = _members(issue, 2)
        unrelated = str(uuid.uuid4())
        _import(environment, None, [reviewed, unrelated], project=issue.project)

        candidates = [("trace", kept), ("trace", reviewed)]
        assert reads.sources_in_review(environment, candidates=candidates) == {
            ("trace", reviewed)
        }
        assert reads.sources_in_review(environment, candidates=[]) == set()

        with (
            _roots(_sdk([kept, reviewed])),
            CaptureQueriesContext(connection) as queries,
        ):
            sample = reads.issue_sample(issue, environment)

        assert [one.member_id for one in sample.picks] == [kept]
        review_queries = [
            q["sql"] for q in queries if "evidence_import_case" in q["sql"]
        ]
        assert review_queries
        assert all(reviewed in sql and unrelated not in sql for sql in review_queries)

    @pytest.mark.parametrize(
        "error_cls", ["clickhouse", "clickhouse_connect", "timeout"]
    )
    def test_member_units_raises_retryable_503_on_clickhouse_failure(
        self, issue, environment, error_cls
    ):
        from clickhouse_connect.driver.exceptions import ClickHouseError

        from tracer.services.clickhouse.client import CHError

        traces = _members(issue, 2)
        if error_cls == "clickhouse":
            exc: Exception = CHError("clickhouse down")
        elif error_cls == "clickhouse_connect":
            exc = ClickHouseError("http transport down")
        else:
            exc = TimeoutError()
        with _roots(_sdk(traces)) as reader:
            reader.return_value.trace_units.side_effect = exc
            with pytest.raises(HostedHarnessError) as refused:
                reads.issue_sample(issue, environment)

        assert (
            refused.value.code,
            refused.value.status_code,
            refused.value.retryable,
        ) == ("fix_traces_unreadable", 503, True)

    def test_member_units_does_not_mask_unrelated_errors_when_ch_driver_unavailable(
        self, issue, environment
    ):
        traces = _members(issue, 2)
        with (
            patch("tracer.services.clickhouse.client.CLICKHOUSE_AVAILABLE", False),
            patch("tracer.services.clickhouse.client.CHError", Exception),
            _roots(_sdk(traces)) as reader,
        ):
            reader.return_value.trace_units.side_effect = RuntimeError("bug")
            with pytest.raises(RuntimeError, match="bug"):
                reads.issue_sample(issue, environment)

    @pytest.mark.parametrize("stored_title", ["", None])
    def test_issue_view_normalises_blank_title_to_none(self, project, stored_title):
        blank_issue = _issue(project, f"S-BLANK-{uuid.uuid4().hex[:6]}")
        TraceErrorGroup.objects.filter(id=blank_issue.id).update(title=stored_title)
        blank_issue.refresh_from_db()

        view = reads.issue_view(blank_issue)

        assert view is not None
        assert view["title"] is None
        blank_issue.refresh_from_db()
        assert blank_issue.title == stored_title


class TestPhase:
    def test_the_phase_comes_from_what_the_job_holds(
        self, environment, issue, source_run
    ):
        made = _import(environment, issue, ["t1", "t2"])
        job = _job(environment, made)
        assert reads.issue_job_phase(job) == IssueJobPhase.BLOCKED

        EvidenceImport.objects.filter(id=made.id).update(drafting_job=source_run)
        job.evidence_import.refresh_from_db()
        assert reads.issue_job_phase(job) == IssueJobPhase.DRAFTING

        EvidenceImport.objects.filter(id=made.id).update(drafting_job=None)
        job.evidence_import.refresh_from_db()
        EvidenceImportCase.objects.filter(evidence_import=made, source_id="t1").update(
            status="drafted"
        )
        assert reads.issue_job_phase(job) == IssueJobPhase.REVIEW

        job.baseline_run = source_run
        assert reads.issue_job_phase(job) == IssueJobPhase.MEASURING

        job.fix_run = _fix_run(source_run)
        assert reads.issue_job_phase(job) == IssueJobPhase.LAUNCHED

        job.ending = {"code": "stopped", "message": "Stopped"}
        assert reads.issue_job_phase(job) == IssueJobPhase.ENDED

    def test_a_repeat_of_a_scenario_not_added_yet_cannot_run(self, environment, issue):
        elsewhere = _import(
            environment, None, ["t1"], project=issue.project, status="drafted"
        )
        made = _import(environment, issue, ["t1"], status="duplicate")
        EvidenceImportCase.objects.filter(evidence_import=made).update(
            duplicate_of=elsewhere.cases.get()
        )
        job = _job(environment, made)
        assert reads.issue_job_phase(job) == IssueJobPhase.BLOCKED

        elsewhere.cases.update(status="added")
        assert reads.issue_job_phase(job) == IssueJobPhase.REVIEW


class TestLinks:
    def test_stored_source_and_reused_display_id_resolve_separately(
        self, project, issue
    ):
        target = _issue(project, "target")
        issue.deleted, issue.redirect_to = True, target
        issue.save(update_fields=["deleted", "redirect_to"])
        replacement = _issue(project, issue.cluster_id)
        assert reads.live_issue(issue) == target
        assert reads.requested_issue(issue.cluster_id, project) == replacement

    def test_cross_project_redirect_is_not_followed_in_either_direction(
        self, environment, project, issue
    ):
        other = Project.objects.create(
            name="Other",
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        source = _issue(other, "retired", deleted=True, redirect_to=issue)
        _job(environment, _import(environment, source, []))
        assert reads.live_issue(source) is None
        assert reads.jobs_of_issues([issue]) == {}
        source.redirect_to = source
        source.save(update_fields=["redirect_to"])
        assert reads.live_issue(source) is None
        source.redirect_to = None
        source.save(update_fields=["redirect_to"])
        assert reads.live_issue(source) is None

    def test_reverse_and_forward_reads_share_the_depth_limit(
        self, environment, project
    ):
        from tracer.queries.grouping_redirect import MAX_ISSUE_REDIRECT_EDGES

        target = _issue(project, "live")
        source = target
        for depth in range(MAX_ISSUE_REDIRECT_EDGES):
            source = _issue(project, f"old-{depth}", deleted=True, redirect_to=source)
        allowed = _job(environment, _import(environment, source, []))
        beyond = _issue(project, "beyond", deleted=True, redirect_to=source)
        _job(environment, _import(environment, beyond, []))
        assert reads.live_issue(source) == target
        assert reads.live_issue(beyond) is None
        assert reads.jobs_of_issues([target]) == {target.id: [allowed]}

    def test_a_retried_epoch_keeps_its_issue(self, environment, issue, source_run):
        first = _fix_run(source_run, state=AgentFixRun.State.FAILED)
        retry = _fix_run(source_run, retried_from=first)
        job = _job(environment, _import(environment, issue, ["t1"]), fix_run=first)

        assert reads.job_epoch(job) == retry
        assert reads.jobs_of_epochs([retry]) == {retry.id: job}

    def test_a_merged_issue_shows_on_the_issue_it_was_merged_into(
        self, environment, issue, project
    ):
        into = _issue(project, "S-REFUND-2")
        job = _job(environment, _import(environment, issue, ["t1"]))
        TraceErrorGroup.all_objects.filter(id=issue.id).update(
            deleted=True, redirect_to=into
        )
        issue.refresh_from_db()

        assert reads.jobs_of_issues([into]) == {into.id: [job]}
        assert reads.live_issue(issue) == into

    def test_an_issue_merged_four_times_over_still_holds_its_open_job(
        self, environment, issue, user
    ):
        job, _case = _in_review(environment, issue, user)
        live = _merged_four_times(issue)

        assert reads.live_issue(issue) == live
        assert reads.open_job(live) == job
        assert reads.jobs_of_issues([live]) == {live.id: [job]}
        [found] = reads.jobs_of_issues([live])[live.id]
        assert reads.issue_job_view(found)["issue"]["cluster_id"] == live.cluster_id

    def test_a_merge_into_another_project_s_issue_is_not_followed(
        self, environment, issue
    ):
        other = Project.objects.create(
            name="Billing agent",
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        into = _issue(other, "S-OTHER-1")
        _job(environment, _import(environment, issue, ["t1"]))
        TraceErrorGroup.all_objects.filter(id=issue.id).update(
            deleted=True, redirect_to=into
        )

        assert reads.jobs_of_issues([into]) == {}

    def test_a_deleted_environment_holds_its_issue_no_more(
        self, environment, issue, user
    ):
        _in_review(environment, issue, user)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            deleted=True
        )

        assert reads.jobs_of_issues([issue]) == {}

    def test_the_limit_counts_only_what_the_suite_still_holds(self, environment, issue):
        made = _import(environment, issue, ["t1", "t2"], status="added")
        EvidenceImportCase.objects.filter(evidence_import=made, source_id="t1").update(
            scenario_key=KEYS[0]
        )
        EvidenceImportCase.objects.filter(evidence_import=made, source_id="t2").update(
            scenario_key="removed-since"
        )

        assert reads.issue_scenarios(environment) == {KEYS[0]: issue}


class TestMergeLimit:
    """Forward, from an issue to the live issue its merges redirect to, and back, from
    a live issue to the issues merged into it, stop at the same number of merges."""

    def test_the_limit_is_a_hundred_merges(self):
        assert MAX_ISSUE_REDIRECT_EDGES == 100

    @pytest.mark.parametrize("edges", [0, 1, 3, 4, 99, 100])
    def test_both_ways_name_the_same_issue_up_to_the_limit(
        self, environment, project, edges
    ):
        chain = _merged_chain(project, edges)
        first, live = chain[0], chain[-1]
        job = _job(environment, _import(environment, first, ["t1"]))

        assert _forward(first) == live.cluster_id
        assert reads.live_issue(first) == live
        assert reads.jobs_of_issues([live]) == {live.id: [job]}

    def test_one_merge_past_the_limit_is_followed_neither_way(
        self, environment, project
    ):
        chain = _merged_chain(project, MAX_ISSUE_REDIRECT_EDGES + 1)
        first, live = chain[0], chain[-1]
        _job(environment, _import(environment, first, ["t1"]))
        table = TraceErrorGroup._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            assert _forward(first) is None
        # The first issue, then one read per merge it may follow: never the one past.
        hits = [one for one in queries.captured_queries if table in one["sql"]]
        assert len(hits) == 1 + MAX_ISSUE_REDIRECT_EDGES
        assert reads.live_issue(first) is None
        assert reads.jobs_of_issues([live]) == {}
        reached = reads._merged_into({live.id: project.id})
        assert set(reached) == {one.id for one in chain[1:]}
        # The next issue is at the limit: both ways still reach it.
        assert _forward(chain[1]) == live.cluster_id

    def test_an_issue_merged_into_itself_names_no_issue(self, environment, project):
        looped = _issue(project, "S-LOOP-1")
        TraceErrorGroup.all_objects.filter(id=looped.id).update(
            deleted=True, redirect_to=looped
        )
        looped.refresh_from_db()
        live = _issue(project, "S-LIVE-1")
        _job(environment, _import(environment, looped, ["t1"]))

        assert _forward(looped) is None
        assert reads.live_issue(looped) is None
        assert reads.jobs_of_issues([live]) == {}
        assert set(reads._merged_into({looped.id: project.id})) == {looped.id}

    def test_two_issues_merged_into_each_other_name_no_issue(
        self, environment, project
    ):
        one = _issue(project, "S-LOOP-1")
        two = _issue(project, "S-LOOP-2")
        TraceErrorGroup.all_objects.filter(id=one.id).update(
            deleted=True, redirect_to=two
        )
        TraceErrorGroup.all_objects.filter(id=two.id).update(
            deleted=True, redirect_to=one
        )
        one.refresh_from_db()
        two.refresh_from_db()
        live = _issue(project, "S-LIVE-1")
        _job(environment, _import(environment, one, ["t1"]))

        assert (_forward(one), _forward(two)) == (None, None)
        assert (reads.live_issue(one), reads.live_issue(two)) == (None, None)
        assert reads.jobs_of_issues([live]) == {}
        assert set(reads._merged_into({one.id: project.id})) == {one.id, two.id}

    def test_a_missing_issue_or_a_merge_into_nothing_names_no_issue(self, project):
        retired = _issue(project, "S-RETIRED-1", deleted=True)

        assert resolve_issue_redirect("S-NOWHERE-1", [str(project.id)]) is None
        assert _forward(retired) is None
        assert reads.live_issue(retired) is None

    def test_an_issue_is_found_only_in_its_own_project(self, project, other_project):
        first, live = _merged_chain(project, 1)
        both = [str(other_project.id), str(project.id)]

        assert resolve_issue_redirect(first.cluster_id, [str(other_project.id)]) is None
        assert resolve_issue_redirect(first.cluster_id, both) == {
            "requested_cluster_id": first.cluster_id,
            "resolved_cluster_id": live.cluster_id,
        }

    def test_a_merge_from_another_project_is_followed_neither_way(
        self, environment, project, other_project
    ):
        live = _issue(project, "S-LIVE-1")
        first = _issue(other_project, "S-OTHER-1", deleted=True, redirect_to=live)
        _job(environment, _import(environment, first, ["t1"]))
        both = [str(project.id), str(other_project.id)]

        assert resolve_issue_redirect(first.cluster_id, both) is None
        assert reads.live_issue(first) is None
        assert reads.jobs_of_issues([live]) == {}

    def test_a_merge_through_another_project_is_followed_neither_way(
        self, environment, project, other_project
    ):
        live = _issue(project, "S-LIVE-1")
        middle = _issue(other_project, "S-OTHER-1", deleted=True, redirect_to=live)
        first = _issue(project, "S-FIRST-1", deleted=True, redirect_to=middle)
        _job(environment, _import(environment, first, ["t1"]))
        both = [str(project.id), str(other_project.id)]

        assert resolve_issue_redirect(first.cluster_id, both) is None
        assert reads.live_issue(first) is None
        assert reads.jobs_of_issues([live]) == {}

    def test_a_merge_through_a_simulation_issue_is_followed_neither_way(
        self, environment, project
    ):
        run = RunTest.no_workspace_objects.create(
            name="Merge scope",
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
        )
        execution = TestExecution.no_workspace_objects.create(run_test=run)
        live = _issue(project, "S-LIVE-1")
        middle = _issue(
            project,
            "S-SIM-1",
            deleted=True,
            redirect_to=live,
            target_type="simulation",
            test_execution=execution,
        )
        first = _issue(project, "S-FIRST-1", deleted=True, redirect_to=middle)
        _job(environment, _import(environment, first, ["t1"]))

        assert _forward(first) is None
        assert reads.live_issue(first) is None
        assert reads.jobs_of_issues([live]) == {}

    def test_every_branch_merged_in_holds_its_jobs_newest_first(
        self, environment, project
    ):
        live = _issue(project, "S-LIVE-1")
        near = _issue(project, "S-NEAR-1", deleted=True, redirect_to=live)
        middle = _issue(project, "S-FAR-2", deleted=True, redirect_to=live)
        far = _issue(project, "S-FAR-1", deleted=True, redirect_to=middle)
        # Made oldest first, dated the other way: the newest job is the farthest one's.
        made = [
            _job(environment, _import(environment, one, [f"t{n}"]))
            for n, one in enumerate((far, live, near))
        ]
        for age, job in enumerate(made):
            AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
                created_at=T0 - timedelta(minutes=age)
            )
        mine = _mine(environment)
        none = HostedHarnessJob.no_workspace_objects.none()

        assert reads.jobs_of_issues([live]) == {live.id: made}
        assert reads.jobs_of_issues([live], environments=mine) == {live.id: made}
        assert reads.jobs_of_issues([live], environments=none) == {}
        assert (reads.live_issue(near), reads.live_issue(far)) == (live, live)


class TestCreate:
    def test_four_merges_preserve_an_older_open_job(self, environment, issue, user):
        open_job, _ = _in_review(environment, issue, user)
        for depth in range(4):
            target = _issue(issue.project, f"merged-{depth}")
            issue.deleted, issue.redirect_to = True, target
            issue.save(update_fields=["deleted", "redirect_to"])
            issue = target
        assert reads.jobs_of_issues([issue]) == {issue.id: [open_job]}
        status = reads.issue_status_page([issue], _mine(environment))[issue.pk]
        assert status["id"] == open_job.id
        assert status["issue"]["cluster_id"] == issue.cluster_id
        newer = _job(environment, _import(environment, issue, []))
        assert (
            reads.issue_status_page([issue], _mine(environment))[issue.pk]["id"]
            == newer.pk
        )
        traces = _members(issue, 2)
        with _roots(_sdk(traces)), pytest.raises(HostedHarnessError) as refused:
            jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=traces,
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )
        assert refused.value.code == "issue_epoch_open"
        assert refused.value.details == {"job_id": str(open_job.id)}

    def test_evidence_read_precedes_environment_row_lock(
        self, environment, issue, user, boundaries
    ):
        picks = _members(issue, 1)
        with (
            _roots(_sdk(picks)) as reader,
            CaptureQueriesContext(connection) as queries,
        ):
            fetch = reader.return_value.roots_by_trace_ids
            read = fetch.side_effect
            locked_at_read = []

            def trace_read(*args, **kwargs):
                locked_at_read.append(
                    any(
                        "FOR UPDATE" in query["sql"]
                        and HostedHarnessJob._meta.db_table in query["sql"]
                        for query in queries.captured_queries
                    )
                )
                return read(*args, **kwargs)

            fetch.side_effect = trace_read
            jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=picks,
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )
        assert locked_at_read == [False]

    def test_a_repeat_is_read_before_the_environment_row_lock(
        self, environment, issue, user
    ):
        (pick,) = _members(issue, 1)
        with _roots(_sdk([pick])):
            first = _import_traces(environment, issue, user, [pick])

        with _roots(_sdk([pick])) as reader, CaptureQueriesContext(connection) as seen:
            locked_at_read = _watch_reads(reader, seen)
            second = _import_traces(environment, issue, user, [pick])

        # The pick's own read, then the read of the case it repeats: neither under
        # the lock. A read made under it would be noted True.
        assert locked_at_read == [False, False]
        original = first.cases.get()
        repeat = second.cases.get()
        assert (original.status, repeat.status) == ("pending", "duplicate")
        assert repeat.duplicate_of_id == original.id

    def test_a_changed_source_is_told_before_the_environment_row_lock(
        self, environment, issue, user
    ):
        (pick,) = _members(issue, 1)
        with _roots(_sdk([pick])):
            first = _import_traces(environment, issue, user, [pick])

        with (
            _roots(_sdk([pick]), said="Refund order apple bread") as reader,
            CaptureQueriesContext(connection) as seen,
        ):
            locked_at_read = _watch_reads(reader, seen)
            second = _import_traces(environment, issue, user, [pick])

        assert locked_at_read == [False, False]
        original = first.cases.get()
        retry = second.cases.get()
        assert (original.status, retry.status) == ("discarded", "pending")
        assert retry.duplicate_of_id is None

    def test_a_repeat_that_cannot_be_read_counts_as_changed(
        self, environment, issue, user
    ):
        # Keeps the best-effort read as it was; it holds with or without the read
        # made before the lock, so it does not pin where the read is made.
        (pick,) = _members(issue, 1)
        with _roots(_sdk([pick])):
            first = _import_traces(environment, issue, user, [pick])

        with (
            _roots(_sdk([pick])),
            patch(
                "simulate.services.evidence_import.current_evidence",
                side_effect=ConnectionError,
            ),
        ):
            second = _import_traces(environment, issue, user, [pick])

        assert first.cases.get().status == "pending"
        retry = second.cases.get()
        assert (retry.status, retry.duplicate_of_id) == ("pending", None)

    def test_an_epoch_reads_the_cases_it_repeats_before_the_row_lock(
        self, environment, issue, user, boundaries
    ):
        # Another source of the same conversation, waiting in an import: the pick
        # repeats it, so the epoch is refused, but only after the repeat is read.
        elsewhere = str(uuid.uuid4())
        (pick,) = _members(issue, 1)
        said = "Refund order apple bread"
        with _roots(_sdk([elsewhere, pick]), said=said):
            _import_traces(environment, issue, user, [elsewhere])

        with (
            _roots(_sdk([elsewhere, pick]), said=said) as reader,
            CaptureQueriesContext(connection) as seen,
            pytest.raises(HostedHarnessError) as refused,
        ):
            locked_at_read = _watch_reads(reader, seen)
            jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=[pick],
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        assert refused.value.code == "issue_epoch_picks_in_review"
        assert locked_at_read == [False, False]
        boundaries.drafting.assert_not_called()

    def test_an_error_feed_import_reads_a_repeat_before_the_environment_row_lock(
        self, environment, issue, user
    ):
        (pick,) = _members(issue, 1)
        with _roots(_sdk([pick])):
            first = _import_traces(environment, issue, user, [pick])

        with _roots(_sdk([pick])) as reader, CaptureQueriesContext(connection) as seen:
            locked_at_read = _watch_reads(reader, seen)
            second, _evidence = create_error_feed_import(
                environment=environment,
                project=issue.project,
                picks=[
                    ErrorFeedPick(
                        cluster_id=issue.cluster_id, source_id=pick, unit="trace"
                    )
                ],
                user=user,
            )

        # The pick's own read, then the read of the trace import it repeats: neither
        # under the lock. Without the read made ahead the second is made under it
        # and noted True.
        assert locked_at_read == [False, False]
        original = first.cases.get()
        repeat = second.cases.get()
        assert (original.status, repeat.status) == ("pending", "duplicate")
        assert repeat.duplicate_of_id == original.id

    def test_a_queued_source_reads_a_repeat_before_the_environment_row_lock(
        self, environment, issue, user
    ):
        # Another source of the same conversation, waiting in an import: the queued
        # case of a second import repeats it once its source is read.
        elsewhere, queued = str(uuid.uuid4()), str(uuid.uuid4())
        said = "Refund order apple bread"
        with _roots(_sdk([elsewhere, queued]), said=said):
            first = _import_traces(environment, issue, user, [elsewhere])
        waiting = _import(environment, issue, [queued], status="queued")

        with (
            _roots(_sdk([elsewhere, queued]), said=said) as reader,
            CaptureQueriesContext(connection) as seen,
        ):
            locked_at_read = _watch_reads(reader, seen)
            start_next_batch(str(waiting.id))

        # The queued source's read, then the read of the case it repeats: neither
        # under the lock. Without the read made ahead the second is made under it
        # (True), or, with the empty reads the batch is given instead, not made.
        assert locked_at_read == [False, False]
        original = first.cases.get()
        repeat = waiting.cases.get()
        assert (original.status, repeat.status) == ("pending", "duplicate")
        assert repeat.duplicate_of_id == original.id

    def test_the_picks_are_imported_and_drafted(
        self, environment, issue, user, boundaries
    ):
        traces = _members(issue, 3)

        with _roots(_sdk(traces)):
            job = jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=traces[:2],
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        made = job.evidence_import
        assert (made.source_issue_id, made.source_kind) == (issue.id, "trace")
        assert list(made.cases.values_list("source_id", "status")) == [
            (traces[0], "pending"),
            (traces[1], "pending"),
        ]
        assert [one["reason"] for one in job.sample] == ["recent", "recent"]
        (drafted, pending), kwargs = boundaries.drafting.call_args
        assert drafted == made
        assert set(pending) == {str(one.id) for one in made.cases.all()}
        assert set(kwargs["shows"].values()) == {"failure"}

    def test_two_picks_of_one_conversation_are_drafted_once(
        self, environment, issue, user, boundaries
    ):
        traces = _members(issue, 2)

        with _roots(_sdk(traces), said="Refund order 42"):
            job = jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=traces,
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        first, repeat = job.evidence_import.cases.order_by("position")
        assert (first.status, repeat.status) == ("pending", "duplicate")
        assert repeat.duplicate_of_id == first.id
        (_made, pending), _kwargs = boundaries.drafting.call_args
        assert pending == [str(first.id)]

    def test_an_issue_with_an_open_job_opens_it_instead(self, environment, issue, user):
        traces = _members(issue, 2)
        open_job, _case = _in_review(environment, issue, user)

        with _roots(_sdk(traces)), pytest.raises(HostedHarnessError) as refused:
            jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=traces,
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        assert refused.value.code == "issue_epoch_open"
        assert refused.value.details == {"job_id": str(open_job.id)}

    def test_an_issue_merged_four_times_over_opens_its_open_job_instead(
        self, environment, issue, user
    ):
        held, _case = _in_review(environment, issue, user)
        live = _merged_four_times(issue)
        traces = _members(live, 2)

        with _roots(_sdk(traces)), pytest.raises(HostedHarnessError) as refused:
            jobs.create_issue_job(
                live,
                environment=environment,
                member_ids=traces,
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        assert refused.value.code == "issue_epoch_open"
        assert refused.value.details == {"job_id": str(held.id)}

    def test_an_open_job_the_caller_cannot_open_is_not_named(
        self, environment, issue, user
    ):
        traces = _members(issue, 2)
        _in_review(environment, issue, user)

        with _roots(_sdk(traces)), pytest.raises(HostedHarnessError) as refused:
            jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=traces,
                user=user,
                endpoint_base_url="https://platform.test",
                environments=HostedHarnessJob.no_workspace_objects.none(),
            )

        assert refused.value.code == "issue_epoch_open"
        assert refused.value.message == reads.OPEN_ELSEWHERE
        assert not refused.value.details

    @pytest.mark.django_db(transaction=True)
    def test_overlapping_source_locks_are_ordered_without_deadlock(
        self, environment, issue, user, workspace, boundaries
    ):
        other = _issue(issue.project, "S-REFUND-2")
        picks = _members(issue, 2)
        others = _members(other, 2)
        a, b = sorted(str(uuid.uuid4()) for _ in range(2))
        traces = {
            pick: ("chain", session)
            for pick, session in zip(picks + others, [a, b, b, a], strict=True)
        }
        rendezvous = Barrier(2)
        worker = local()
        acquire = jobs.advisory_xact_lock

        def lock(key):
            if key.startswith("issue-epoch-source:"):
                if not worker.order:
                    rendezvous.wait(timeout=10)
                worker.order.append(key.rsplit(":", 1)[1])
            acquire(key)

        def start(owner, members):
            worker.order = []
            with (
                closing(connection),
                workspace_context(workspace, organization=user.organization),
            ):
                try:
                    jobs.create_issue_job(
                        owner,
                        environment=environment,
                        member_ids=members,
                        user=user,
                        endpoint_base_url="https://platform.test",
                        environments=_mine(environment),
                    )
                except HostedHarnessError as exc:
                    outcome = exc.code
                else:
                    outcome = "created"
                return outcome, worker.order

        with (
            _roots(traces) as reader,
            patch.object(jobs, "advisory_xact_lock", lock),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            reader.return_value.roots_by_session_ids.return_value = [
                _root(pick, session=session, input=_said_by(pick), output="Yes")
                for pick, (_, session) in traces.items()
            ]
            futures = [
                pool.submit(start, issue, picks),
                pool.submit(start, other, others),
            ]
            results = [future.result(timeout=20) for future in futures]

        assert sorted(outcome for outcome, _ in results) == [
            "created",
            "issue_epoch_picks_in_review",
        ]
        assert all(order == [a, b] for _, order in results)
        boundaries.drafting.assert_called_once()

    def test_a_pick_another_import_reviews_is_named_and_nothing_is_kept(
        self, environment, issue, user, boundaries
    ):
        kept, reviewed = _members(issue, 2)
        _import(environment, None, [reviewed], project=issue.project)
        before = EvidenceImport.objects.count()

        with (
            _roots(_sdk([kept, reviewed])),
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=[kept, reviewed],
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        assert refused.value.code == "issue_epoch_picks_in_review"
        assert refused.value.details == {"member_ids": [reviewed]}
        assert EvidenceImport.objects.count() == before
        assert not AgentFixIssueJob.no_workspace_objects.exists()
        boundaries.drafting.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_review_guard_rechecks_under_environment_lock(
        self, environment, issue, user, workspace, boundaries
    ):
        (pick,) = _members(issue, 1)
        read = jobs.import_evidence
        check = jobs.sources_awaiting_review
        made = []
        checked_under_lock = []

        def plain_import():
            with (
                closing(connection),
                workspace_context(workspace, organization=user.organization),
            ):
                with _roots(_sdk([pick]), said="Different conversation"):
                    imported, _ = create_evidence_import(
                        environment=environment,
                        project=issue.project,
                        source_kind="trace",
                        source_ids=[pick],
                        user=user,
                    )
                return imported.pk

        with (
            _roots(_sdk([pick])),
            ThreadPoolExecutor(max_workers=1) as pool,
            CaptureQueriesContext(connection) as queries,
        ):

            def after_read(*args):
                evidence = read(*args)
                made.append(pool.submit(plain_import).result(timeout=10))
                return evidence

            def guard(*args, **kwargs):
                if made:
                    checked_under_lock.append(
                        any(
                            "FOR UPDATE" in q["sql"]
                            and HostedHarnessJob._meta.db_table in q["sql"]
                            for q in queries.captured_queries
                        )
                    )
                return check(*args, **kwargs)

            with (
                patch.object(jobs, "import_evidence", after_read),
                patch.object(jobs, "sources_awaiting_review", guard),
                pytest.raises(HostedHarnessError) as refused,
            ):
                jobs.create_issue_job(
                    issue,
                    environment=environment,
                    member_ids=[pick],
                    user=user,
                    endpoint_base_url="https://platform.test",
                    environments=_mine(environment),
                )

        assert refused.value.code == "issue_epoch_picks_in_review"
        assert checked_under_lock == [True]
        case = EvidenceImportCase.objects.get(source_id=pick)
        assert (case.evidence_import_id, case.status) == (made[0], "pending")
        boundaries.drafting.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_issue_jobs_cannot_both_take_the_same_session(
        self, environment, issue, user, workspace, boundaries
    ):
        other = _issue(issue.project, "S-REFUND-2")
        (first,) = _members(issue, 1)
        (second,) = _members(other, 1)
        session = str(uuid.uuid4())
        traces = dict.fromkeys((first, second), ("chain", session))
        at_source_lock = Event()

        def start(owner, pick):
            return jobs.create_issue_job(
                owner,
                environment=environment,
                member_ids=[pick],
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        acquire = jobs.advisory_xact_lock

        def signal_source_lock(key):
            if key.startswith("issue-epoch-source:"):
                at_source_lock.set()
            acquire(key)

        def start_second():
            with (
                closing(connection),
                workspace_context(workspace, organization=user.organization),
                patch.object(
                    jobs, "advisory_xact_lock", side_effect=signal_source_lock
                ),
            ):
                return start(other, second)

        with _roots(traces) as reader, ThreadPoolExecutor(max_workers=1) as pool:
            reader.return_value.roots_by_session_ids.return_value = [
                _root(trace, session=session, input="Refund?", output="Yes")
                for trace in traces
            ]
            reader.return_value.activity_by_trace_ids.side_effect = ConnectionError
            with transaction.atomic():
                winner = start(issue, first)
                case = winner.evidence_import.cases.get()
                assert case.digest == case.content_digest == ""
                contender = pool.submit(start_second)
                # Keep the winner invisible until the contender requests the same source.
                # A check made before that lock would already have missed the case.
                assert at_source_lock.wait(10), "second start did not reach lock"
            with pytest.raises(HostedHarnessError) as refused:
                contender.result(timeout=10)

        assert refused.value.code == "issue_epoch_picks_in_review"
        assert refused.value.details == {"member_ids": [second]}
        assert (
            AgentFixIssueJob.no_workspace_objects.get(environment=environment) == winner
        )
        made = EvidenceImport.objects.get(environment=environment)
        assert made == winner.evidence_import
        reader.return_value.roots_by_session_ids.assert_called_once()
        case.refresh_from_db()
        assert (case.source_id, case.status) == (session, "pending")
        boundaries.drafting.assert_called_once()

    def test_a_pick_in_review_is_named_while_its_history_cannot_be_read(
        self, environment, issue, user, boundaries
    ):
        kept, reviewed = _members(issue, 2)
        with _roots(_sdk([reviewed])):
            other, _evidence = create_evidence_import(
                environment=environment,
                project=issue.project,
                source_kind="trace",
                source_ids=[reviewed],
                user=user,
            )
        waiting = other.cases.get()
        assert waiting.status == "pending" and waiting.digest
        before = EvidenceImport.objects.count()

        with (
            _roots(_sdk([kept, reviewed])),
            patch(
                "simulate.services.evidence_import.current_evidence",
                side_effect=ConnectionError,
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=[kept, reviewed],
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        assert refused.value.code == "issue_epoch_picks_in_review"
        assert refused.value.details == {"member_ids": [reviewed]}
        assert EvidenceImport.objects.count() == before
        waiting.refresh_from_db()
        assert waiting.status == "pending"
        assert not AgentFixIssueJob.no_workspace_objects.exists()
        boundaries.drafting.assert_not_called()

    @pytest.mark.parametrize(
        "unrelated",
        [
            pytest.param(_in_another_environment, id="another-environment"),
            pytest.param(_in_a_deleted_import, id="deleted-import"),
            pytest.param(_discarded, id="discarded"),
            pytest.param(_a_repeat, id="duplicate"),
            pytest.param(_a_stale_draft, id="stale-draft"),
            pytest.param(_added_and_gone_from_the_suite, id="added-gone-from-suite"),
        ],
    )
    def test_a_pick_no_other_import_still_reviews_is_drafted(
        self, environment, issue, user, workspace, boundaries, unrelated
    ):
        # One pick per case: two picks' texts can redact to one fingerprint, and
        # the second would be stored as a repeat of the first.
        (pick,) = _members(issue, 1)
        unrelated(environment, issue, pick, user=user, workspace=workspace)

        with _roots(_sdk([pick])):
            job = jobs.create_issue_job(
                issue,
                environment=environment,
                member_ids=[pick],
                user=user,
                endpoint_base_url="https://platform.test",
                environments=_mine(environment),
            )

        assert list(
            job.evidence_import.cases.order_by("position").values_list(
                "source_id", "status"
            )
        ) == [(pick, "pending")]
        (_made, pending), _kwargs = boundaries.drafting.call_args
        assert pending == [str(job.evidence_import.cases.get().id)]

    def test_picks_of_two_kinds_or_outside_the_issue_are_refused(
        self, environment, issue, user
    ):
        sdk, call = _members(issue, 2)
        stranger = str(uuid.uuid4())

        with _roots({sdk: ("chain", None), call: ("conversation", None)}):
            for picks, code in (
                ([sdk, call], "issue_epoch_mixed_units"),
                ([sdk, stranger], "issue_epoch_not_member"),
            ):
                with pytest.raises(HostedHarnessError) as refused:
                    jobs.create_issue_job(
                        issue,
                        environment=environment,
                        member_ids=picks,
                        user=user,
                        endpoint_base_url="https://platform.test",
                        environments=_mine(environment),
                    )
                assert refused.value.code == code


def _expect_unlocked_reads(github):
    # pytest-django may wrap the test in a transaction, but neither external
    # read may run in a transaction opened by the job.
    outer = tuple(connection.atomic_blocks)

    def unlocked(*args, **kwargs):
        assert tuple(connection.atomic_blocks) == outer
        return DEFAULT

    github.listing.side_effect = unlocked
    github.archive.side_effect = unlocked


class TestRunEpoch:
    def test_an_issue_no_longer_in_review_is_refused_without_a_tree_check(
        self, environment, issue, user
    ):
        job, case = _in_review(environment, issue, user)
        EvidenceImportCase.objects.filter(id=case.id).update(status="discarded")

        with (
            patch.object(jobs, "check_tree") as check,
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "issue_epoch_not_in_review"
        check.assert_not_called()

    def test_identical_repeat_run_returns_existing_job_without_duplicate_side_effects(
        self,
        environment,
        issue,
        user,
        boundaries,
        django_capture_on_commit_callbacks,
    ):
        job, case = _in_review(environment, issue, user)
        stale_snapshot = AgentFixIssueJob.no_workspace_objects.select_related(
            "evidence_import"
        ).get(id=job.id)

        with (
            patch.object(jobs, "add_to_suite", wraps=jobs.add_to_suite) as add_spy,
            django_capture_on_commit_callbacks(execute=True),
        ):
            first = jobs.run_issue_job(
                job, case_ids=[str(case.id)], launch=LAUNCH, user=user
            )
            # Sequential retry after commit (job already MEASURING).
            second = jobs.run_issue_job(
                first, case_ids=[str(case.id)], launch=LAUNCH, user=user
            )
            # Concurrent-style retry that passed pre-lock checks before commit and
            # enters _run after the first request commits.
            third = jobs._run(
                stale_snapshot,
                case_ids=[str(case.id)],
                launch=LAUNCH,
                user=user,
                tree_check=MagicMock(),
                promotion_reads=MagicMock(),
            )

        assert second.id == first.id
        assert second.baseline_run_id == first.baseline_run_id
        assert third.id == first.id
        assert third.baseline_run_id == first.baseline_run_id
        assert add_spy.call_count == 1
        assert boundaries.dispatch.call_count == 1
        assert boundaries.workflow.call_count == 1

    def test_repeat_run_with_different_picks_or_launch_still_refuses_409(
        self,
        environment,
        issue,
        user,
        django_capture_on_commit_callbacks,
    ):
        job, case = _in_review(environment, issue, user, drafts=2)
        all_cases = _kept(job)
        with django_capture_on_commit_callbacks(execute=True):
            started = jobs.run_issue_job(
                job, case_ids=[str(case.id)], launch=LAUNCH, user=user
            )

        with pytest.raises(HostedHarnessError) as diff_picks:
            jobs.run_issue_job(started, case_ids=all_cases, launch=LAUNCH, user=user)
        assert (diff_picks.value.code, diff_picks.value.status_code) == (
            "issue_epoch_not_in_review",
            409,
        )

        other_launch = LAUNCH.model_copy(
            update={"budget_credits": LAUNCH.budget_credits + 100}
        )
        with pytest.raises(HostedHarnessError) as diff_launch:
            jobs.run_issue_job(
                started, case_ids=[str(case.id)], launch=other_launch, user=user
            )
        assert (diff_launch.value.code, diff_launch.value.status_code) == (
            "issue_epoch_not_in_review",
            409,
        )

        # An ended job must refuse even when the request fingerprint matches.
        AgentFixIssueJob.no_workspace_objects.filter(id=started.id).update(
            ending={"code": "stopped", "message": "Stopped."}
        )
        started.refresh_from_db()
        with pytest.raises(HostedHarnessError) as ended_refusal:
            jobs.run_issue_job(
                started, case_ids=[str(case.id)], launch=LAUNCH, user=user
            )
        assert (ended_refusal.value.code, ended_refusal.value.status_code) == (
            "issue_epoch_not_in_review",
            409,
        )

    @pytest.mark.parametrize("from_issue", [True, False], ids=["issue", "import"])
    def test_a_stale_case_is_refused_without_a_tree_check(
        self, environment, issue, user, from_issue
    ):
        made = _import(
            environment,
            issue if from_issue else None,
            ["t1", "t2"],
            project=issue.project,
        )
        kept, stale = [
            _drafted(environment, case) for case in made.cases.order_by("position")
        ]
        EvidenceImportCase.objects.filter(id=stale.id).update(status="discarded")
        if from_issue:
            review = _job(environment, made, created_by=user)
            launch = jobs.run_issue_job
        else:
            review = made
            launch = jobs.run_import_epoch

        with (
            patch.object(jobs, "check_tree") as check,
            pytest.raises(HostedHarnessError) as refused,
        ):
            launch(
                review,
                case_ids=[str(kept.id), str(stale.id)],
                launch=LAUNCH,
                user=user,
            )

        assert refused.value.code == "evidence_case_not_drafted"
        check.assert_not_called()

    @pytest.mark.parametrize("from_issue", [True, False], ids=["issue", "import"])
    def test_another_import_measuring_refuses_launch_without_a_tree_check(
        self, environment, issue, user, source_run, from_issue
    ):
        measuring = _import(environment, None, ["first"], project=issue.project)
        _job(environment, measuring, baseline_run=source_run)
        made = _import(
            environment, issue if from_issue else None, ["next"], project=issue.project
        )
        case = _drafted(environment, made.cases.get())
        if from_issue:
            review = _job(environment, made, created_by=user)
            launch = jobs.run_issue_job
        else:
            review = made
            launch = jobs.run_import_epoch

        with (
            patch.object(jobs, "check_tree") as check,
            pytest.raises(HostedHarnessError) as refused,
        ):
            launch(review, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert (refused.value.code, refused.value.status_code) == (
            "issue_epoch_measuring",
            409,
        )
        check.assert_not_called()

    def test_an_import_already_in_an_epoch_is_refused_without_a_tree_check(
        self, environment, issue, user
    ):
        made = _import(environment, None, ["t1"], project=issue.project)
        case = _drafted(environment, made.cases.get())
        # The import's job still waits for review: it is open.
        _job(environment, made, created_by=user)

        with (
            patch.object(jobs, "check_tree") as check,
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_import_epoch(
                made, case_ids=[str(case.id)], launch=LAUNCH, user=user
            )

        assert refused.value.code == "evidence_import_in_epoch"
        check.assert_not_called()
        open_jobs = AgentFixIssueJob.no_workspace_objects.filter(evidence_import=made)
        assert open_jobs.count() == 1

    @pytest.mark.parametrize("from_issue", [True, False], ids=["issue", "import"])
    @pytest.mark.parametrize("pin_field", ["commit_sha", "ref"])
    def test_an_oversized_current_version_is_refused_before_creating_the_baseline(
        self, environment, issue, user, settings, boundaries, from_issue, pin_field
    ):
        settings.AGENT_FIX_MAX_TREE_FILES = 1
        # The current version supplies the pin, not the environment payload.
        commit = uuid.uuid4().hex + "a" * 8
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).update(
            source_kind="github",
            source={"repository": "acme/current", pin_field: commit},
            preflight_status="passed",
        )
        made = _import(
            environment, issue if from_issue else None, ["t1"], project=issue.project
        )
        case = _drafted(environment, made.cases.get())
        if from_issue:
            review = _job(environment, made, created_by=user)
            launch = jobs.run_issue_job
        else:
            review = made
            launch = jobs.run_import_epoch
        reply = _listing(2) if from_issue else _listing(1, truncated=True)
        with (
            _github_lists(reply, stored=_tree({"one": b"1", "two": b"2"})) as github,
            patch.object(jobs, "create_selected_harness_run") as create,
            pytest.raises(HostedHarnessError) as refused,
        ):
            _expect_unlocked_reads(github)
            launch(review, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert (refused.value.code, refused.value.status_code) == (
            "fix_tree_too_large",
            413,
        )
        assert github.listing.call_args.args[0] == (
            f"/repos/acme/current/git/trees/{commit}?recursive=1"
        )
        create.assert_not_called()
        boundaries.dispatch.assert_not_called()
        case.refresh_from_db()
        assert case.status == "drafted"
        if from_issue:
            review.refresh_from_db()
            assert review.baseline_run_id is None
        else:
            assert github.record.call_args.kwargs["commit_sha"] == commit
            github.archive.assert_called_once_with(github.record.return_value)
            assert not AgentFixIssueJob.no_workspace_objects.filter(
                evidence_import=made
            ).exists()

    def test_a_private_runtime_requires_its_own_connection_before_baseline(
        self, environment, issue, user, boundaries
    ):
        job, case = _in_review(environment, issue, user)
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )
        runtime.source_kind = "github"
        runtime.source = {"repository": "acme/current", "commit_sha": "a" * 40}
        runtime.agent_payload = {
            **runtime.agent_payload,
            "source_access": {"visibility": "private", "installation_id": "77"},
        }
        runtime.preflight_status = "passed"
        runtime.save(
            update_fields=["source_kind", "source", "agent_payload", "preflight_status"]
        )
        with (
            _github_lists(_listing(1), stored=_tree()) as github,
            patch(
                "integrations.services.github_app.installation_connected",
                return_value=False,
            ) as connected,
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "github_installation_not_connected"
        connected.assert_called_with(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            installation_id="77",
        )
        github.record.assert_not_called()
        github.listing.assert_not_called()
        github.archive.assert_not_called()
        boundaries.dispatch.assert_not_called()
        job.refresh_from_db()
        assert job.baseline_run_id is None

    def test_a_commit_changed_during_the_listing_never_starts_a_baseline(
        self, environment, issue, user
    ):
        job, case = _in_review(environment, issue, user)
        # A legacy version takes its source from the environment payload.
        _pin_github(environment)

        def move_pin(*args, **kwargs):
            _pin_github(environment)
            return _listing(1)

        with (
            _github_lists(_listing(1)) as github,
            patch.object(jobs, "create_selected_harness_run") as create,
            pytest.raises(HostedHarnessError) as refused,
        ):
            github.listing.side_effect = move_pin
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "fix_tree_source_changed"
        github.listing.assert_called_once()
        create.assert_not_called()

    def test_a_commit_changed_after_the_locked_checks_rolls_the_baseline_back(
        self, environment, issue, user, boundaries, django_capture_on_commit_callbacks
    ):
        job, case = _in_review(environment, issue, user, drafts=2)
        source = {"repository": "acme/agent", "ref": "main", "commit_sha": "a" * 40}
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        )
        runtime.update(source_kind="github", source=source, preflight_status="passed")
        suite = environment.suite_version_id
        runs = HostedHarnessJob.no_workspace_objects.count()
        create = jobs.create_selected_harness_run

        def move_pin_and_create(current, **kwargs):
            # Addition and discard have run. Create a real baseline on the new pin.
            assert current.suite_version_id != suite
            assert set(job.evidence_import.cases.values_list("status", flat=True)) == {
                "added",
                "discarded",
            }
            commit = "b" * 40
            runtime.update(source={**source, "commit_sha": commit})
            prove_pair(current)
            baseline, created = create(current, **kwargs)
            assert created and baseline.payload["source"]["commit_sha"] == commit
            return baseline, created

        with (
            _github_lists(_listing(1)) as github,
            patch.object(
                jobs, "create_selected_harness_run", side_effect=move_pin_and_create
            ) as created,
            django_capture_on_commit_callbacks(execute=True),
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "fix_tree_source_changed"
        github.listing.assert_called_once()
        created.assert_called_once()
        boundaries.dispatch.assert_not_called()
        boundaries.workflow.assert_not_called()
        job.refresh_from_db()
        assert job.baseline_run_id is None
        environment.refresh_from_db()
        assert environment.suite_version_id == suite
        assert list(job.evidence_import.cases.values_list("status", flat=True)) == [
            "drafted",
            "drafted",
        ]
        assert HostedHarnessJob.no_workspace_objects.count() == runs

    def test_while_telephony_is_paused_a_launch_is_refused_before_the_suite_changes(
        self, environment, issue, user, settings
    ):
        job, case = _in_review(environment, issue, user)
        _with_connector(environment, "vapi")
        settings.HARNESS_PLATFORM_TELEPHONY_PAUSED = True
        suite = environment.suite_version_id
        members = HarnessSuiteMember.no_workspace_objects.filter(suite_version_id=suite)
        before = list(members.values_list("id", flat=True))

        with (
            patch.object(jobs, "add_to_suite") as added,
            patch.object(jobs, "discard_open_cases") as discarded,
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        # Without the early refusal the baseline's own refusal comes after both.
        assert refused.value.code == PLATFORM_TELEPHONY_PAUSED
        assert refused.value.status_code == 503
        added.assert_not_called()
        discarded.assert_not_called()
        environment.refresh_from_db()
        assert environment.suite_version_id == suite
        assert list(members.values_list("id", flat=True)) == before
        assert EvidenceImportCase.objects.get(id=case.id).status == "drafted"

    def test_the_drafts_join_the_suite_and_the_epoch_starts_from_the_baseline(
        self,
        environment,
        issue,
        user,
        boundaries,
        temporal,
        django_capture_on_commit_callbacks,
    ):
        job, case = _in_review(environment, issue, user)

        with django_capture_on_commit_callbacks(execute=True):
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        job.refresh_from_db()
        environment.refresh_from_db()
        held = set(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=environment.suite_version_id
            ).values_list("scenario_key", flat=True)
        )
        assert case.scenario_key in held
        assert EvidenceImportCase.objects.get(id=case.id).status == "added"
        baseline = job.baseline_run
        assert baseline.suite_version_id == environment.suite_version_id
        assert reads.issue_job_phase(job) == IssueJobPhase.MEASURING
        boundaries.dispatch.assert_called_once()
        boundaries.workflow.assert_called_once_with(str(job.id))

        _receipts(baseline, {case.scenario_key: {"refunded": False}})
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed"
        )
        with django_capture_on_commit_callbacks(execute=True):
            assert jobs.advance_issue_job(str(job.id)) is True

        job.refresh_from_db()
        epoch = job.fix_run
        assert epoch.source_run_id == baseline.id
        assert epoch.request["target_scenario_keys"] == [case.scenario_key]
        assert [one["import_id"] for one in epoch.request["evidence"]] == [
            str(job.evidence_import_id)
        ]
        # Epoch credits are $1 each: the launch's credits are its dollar budget.
        assert epoch.request["budget_usd"] == float(LAUNCH.budget_credits)
        temporal.start.assert_called_once_with(str(epoch.id))

    def test_the_drafts_not_kept_are_discarded(
        self, environment, issue, user, django_capture_on_commit_callbacks
    ):
        job, kept = _in_review(environment, issue, user, drafts=2)

        with django_capture_on_commit_callbacks(execute=True):
            jobs.run_issue_job(job, case_ids=[str(kept.id)], launch=LAUNCH, user=user)

        assert dict(job.evidence_import.cases.values_list("id", "status")) == {
            kept.id: "added",
            job.evidence_import.cases.exclude(id=kept.id).get().id: "discarded",
        }

    def test_an_environment_still_building_refuses_the_run_before_the_baseline(
        self, environment, issue, user
    ):
        job, _case = _in_review(environment, issue, user)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            state="running", environment_version=None
        )

        with (
            patch.object(jobs, "check_tree") as check,
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_issue_job(job, case_ids=_kept(job), launch=LAUNCH, user=user)

        assert refused.value.code == "environment_not_built"
        check.assert_not_called()
        job.refresh_from_db()
        assert job.baseline_run_id is None

    @pytest.mark.parametrize(
        "flag", ["HARNESS_VERSIONING_ENABLED", "HARNESS_BUNDLE_CERTIFY_ENABLED"]
    )
    def test_without_versions_or_builds_the_run_is_refused_before_the_baseline(
        self, environment, issue, user, settings, flag
    ):
        job, case = _in_review(environment, issue, user)
        suite = environment.suite_version_id
        setattr(settings, flag, False)

        with pytest.raises(HostedHarnessError) as refused:
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "fix_unavailable"
        environment.refresh_from_db()
        assert environment.suite_version_id == suite
        job.refresh_from_db()
        assert (job.baseline_run_id, job.ending) == (None, None)

    def test_variations_are_refused_while_the_environment_is_still_building(
        self, environment, source_run
    ):
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            state="running", environment_version=None
        )
        source_run.refresh_from_db()

        refused = variations_blocker(source_run)

        assert refused is not None and refused.code == "environment_not_built"

    # With the floor at 2 and both drafts kept, the epoch writes variations only if
    # one passes, which the baseline has not shown yet: its checks run first anyway.
    def test_a_builder_that_cannot_write_variations_is_named_before_the_baseline(
        self, environment, issue, user, settings
    ):
        settings.AGENT_FIX_MIN_FAILING_CASES = 2
        job, _case = _in_review(environment, issue, user, drafts=2)
        HostedHarnessConversation.no_workspace_objects.filter(
            id=ensure_conversation(environment).id
        ).update(state="retired")
        suite = environment.suite_version_id

        with pytest.raises(HostedHarnessError) as refused:
            jobs.run_issue_job(job, case_ids=_kept(job), launch=LAUNCH, user=user)

        assert refused.value.code == "conversation_workspace_not_ready"
        environment.refresh_from_db()
        assert environment.suite_version_id == suite
        job.refresh_from_db()
        assert job.baseline_run_id is None

    def test_the_variations_room_is_checked_on_the_most_that_can_fail(
        self, environment, issue, user, settings
    ):
        settings.AGENT_FIX_MIN_FAILING_CASES = 2
        job, _case = _in_review(environment, issue, user, drafts=2)
        held = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).count()

        # Room for the two drafts, not for variations of one of them.
        with (
            patch(
                "simulate.services.agent_fix_runs.CHAT_CHECKPOINT_MAX_SCENARIOS",
                held + 2 + VARIATIONS_PER_CASE - 1,
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_issue_job(job, case_ids=_kept(job), launch=LAUNCH, user=user)

        assert refused.value.code == "scenario_limit_exceeded"
        job.refresh_from_db()
        assert job.baseline_run_id is None

    def test_the_time_limit_counts_the_variations_there_can_be(
        self, environment, issue, user, settings, django_capture_on_commit_callbacks
    ):
        settings.AGENT_FIX_MIN_FAILING_CASES = 2
        job, _case = _in_review(environment, issue, user, drafts=2)

        with (
            patch(
                "simulate.services.agent_fix_issue.default_max_minutes",
                side_effect=lambda cases: cases,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            jobs.run_issue_job(
                job,
                case_ids=_kept(job),
                launch=IssueLaunch(surfaces=["prompt"], budget_credits=500),
                user=user,
            )

        job.refresh_from_db()
        environment.refresh_from_db()
        suite = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).count()
        # One of the two can fail while the other passes: variations of that one.
        assert job.launch["max_minutes"] == suite + VARIATIONS_PER_CASE

    def test_room_and_time_limit_use_worst_case_oversampled_count_below_floor(
        self, environment, issue, user, settings, django_capture_on_commit_callbacks
    ):
        # At floor 12 with 6 drafted scenarios, 5 failing adds 20 variations (total 25),
        # which exceeds 6 failing adding 18 variations (total 24).
        settings.AGENT_FIX_MIN_FAILING_CASES = 12
        job, _case = _in_review(environment, issue, user, drafts=6)
        held = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).count()

        # Room for 19 variations (enough for 6 failing -> 18) must refuse because 5 failing needs 20.
        with (
            patch(
                "simulate.services.agent_fix_runs.CHAT_CHECKPOINT_MAX_SCENARIOS",
                held + 6 + 19,
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_issue_job(job, case_ids=_kept(job), launch=LAUNCH, user=user)
        assert refused.value.code == "scenario_limit_exceeded"

        with (
            patch(
                "simulate.services.agent_fix_issue.default_max_minutes",
                side_effect=lambda cases: cases,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            jobs.run_issue_job(
                job,
                case_ids=_kept(job),
                launch=IssueLaunch(surfaces=["prompt"], budget_credits=500),
                user=user,
            )

        job.refresh_from_db()
        environment.refresh_from_db()
        suite = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).count()
        assert job.launch["max_minutes"] == suite + 20

    def test_fewer_scenarios_than_an_epoch_starts_from_are_refused_first(
        self, environment, issue, user, settings
    ):
        settings.AGENT_FIX_MIN_FAILING_CASES = 12
        job, case = _in_review(environment, issue, user)
        suite = environment.suite_version_id

        with pytest.raises(HostedHarnessError) as refused:
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "fix_targets_too_few"
        environment.refresh_from_db()
        assert environment.suite_version_id == suite
        job.refresh_from_db()
        assert (job.baseline_run_id, job.ending) == (None, None)

    def test_a_scenario_not_ready_yet_leaves_the_job_to_try_again(
        self, environment, issue, user
    ):
        job, case = _in_review(environment, issue, user)
        suite = environment.suite_version_id

        with (
            patch(
                "simulate.services.agent_fix_issue.create_selected_harness_run",
                side_effect=HostedHarnessError(
                    "scenario_unavailable", "try again in a moment", status_code=409
                ),
            ),
            pytest.raises(HostedHarnessError),
        ):
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        job.refresh_from_db()
        environment.refresh_from_db()
        assert job.ending is None
        assert environment.suite_version_id == suite
        assert EvidenceImportCase.objects.get(id=case.id).status == "drafted"

    def test_past_the_limit_nothing_joins_the_suite(
        self, environment, issue, user, settings, boundaries
    ):
        settings.AGENT_FIX_ISSUE_SCENARIOS_MAX = 0
        job, case = _in_review(environment, issue, user)
        suite = environment.suite_version_id

        with pytest.raises(HostedHarnessError) as refused:
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "issue_scenarios_limit"
        environment.refresh_from_db()
        assert environment.suite_version_id == suite
        job.refresh_from_db()
        assert (job.baseline_run_id, job.ending) == (None, None)
        assert EvidenceImportCase.objects.get(id=case.id).status == "drafted"

    def test_a_draft_made_on_an_older_environment_ends_the_job(
        self, environment, issue, user
    ):
        job, case = _in_review(environment, issue, user)
        EvidenceImportCase.objects.filter(id=case.id).update(environment_hash="older")

        with pytest.raises(HostedHarnessError) as refused:
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "evidence_draft_stale"
        job.refresh_from_db()
        assert job.ending["code"] == "evidence_draft_stale"
        assert job.baseline_run_id is None
        # The stale draft can go no further, so it holds back no later import.
        assert EvidenceImportCase.objects.get(id=case.id).status == "discarded"

    def test_conflicting_checks_point_at_the_review_s_discard(
        self, environment, issue, user
    ):
        job, _case = _in_review(environment, issue, user, drafts=2)
        first, second = job.evidence_import.cases.order_by("position")
        EvidenceImportCase.objects.filter(id=first.id).update(
            new_sub_goals=[{"name": "no_second_refund", "what": "refused"}]
        )
        EvidenceImportCase.objects.filter(id=second.id).update(
            new_sub_goals=[{"name": "no_second_refund", "what": "something else"}]
        )
        suite = environment.suite_version_id

        with pytest.raises(HostedHarnessError) as refused:
            jobs.run_issue_job(job, case_ids=_kept(job), launch=LAUNCH, user=user)

        assert refused.value.code == "evidence_check_conflict"
        assert refused.value.status_code == 409
        # An issue's import is not listed in Draft imports: the way out is the
        # review's Discard, which stays open because the job is still in review.
        assert "Draft imports" not in refused.value.message
        assert "Discard this review" in refused.value.message
        assert "run Epoch from the issue again" in refused.value.message
        job.refresh_from_db()
        assert job.ending is None
        assert job.baseline_run_id is None
        assert reads.issue_job_phase(job) == IssueJobPhase.REVIEW
        environment.refresh_from_db()
        assert environment.suite_version_id == suite
        assert set(job.evidence_import.cases.values_list("status", flat=True)) == {
            "drafted"
        }

    def test_an_epoch_running_in_the_environment_is_named(
        self, environment, issue, user, source_run
    ):
        job, case = _in_review(environment, issue, user)
        _fix_run(source_run)

        with (
            patch.object(jobs, "check_tree") as check,
            pytest.raises(HostedHarnessError) as refused,
        ):
            jobs.run_issue_job(job, case_ids=[str(case.id)], launch=LAUNCH, user=user)

        assert refused.value.code == "fix_run_active"
        check.assert_not_called()
        job.refresh_from_db()
        assert job.ending is None


class TestAdvance:
    def _measuring(self, environment, issue, user, *, state, held):
        job, case = _in_review(environment, issue, user)
        baseline = _run(environment, key=f"baseline-{job.id}")
        _receipts(baseline, dict.fromkeys(KEYS, held))
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(state=state)
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
            baseline_run=baseline, launch=LAUNCH.model_dump(mode="json")
        )
        job.refresh_from_db()
        return job

    def test_a_commit_first_known_after_the_baseline_can_end_the_job(
        self, environment, issue, user, settings
    ):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )
        settings.AGENT_FIX_MAX_TREE_FILES = 1
        _pin_github(job.baseline_run)
        with _github_lists(
            _listing(1, truncated=True), stored=_tree({"one": b"1", "two": b"2"})
        ) as github:
            _expect_unlocked_reads(github)
            assert jobs.advance_issue_job(str(job.id)) is True

        github.archive.assert_called_once()
        job.refresh_from_db()
        assert job.ending["code"] == "fix_tree_too_large"
        assert job.fix_run_id is None

    @pytest.mark.parametrize(
        ("status", "message", "retryable"),
        [
            (429, "Too many requests", True),
            (403, "You have exceeded a secondary rate limit", True),
            (403, "Resource not accessible by integration", False),
        ],
        ids=["too-many-requests", "secondary-limit", "permission-denied"],
    )
    def test_only_a_rate_limited_repository_refusal_leaves_the_job_measuring(
        self, environment, issue, user, status, message, retryable
    ):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )
        _pin_github(
            job.baseline_run,
            visibility="private",
            installation_id=str(uuid.uuid4().int),
        )
        with (
            patch.object(github_app, "installation_connected", return_value=True),
            patch.object(
                github_app, "installation_credential", return_value=nullcontext("token")
            ),
            patch.object(
                github_app,
                "_send",
                return_value=MagicMock(status_code=status, headers={}, text=message),
            ) as send,
        ):
            if retryable:
                with pytest.raises(HostedHarnessError) as refused:
                    jobs.advance_issue_job(str(job.id))
                assert refused.value.code == "source_unreachable"
                assert refused.value.retryable
            else:
                assert jobs.advance_issue_job(str(job.id)) is True

        assert send.call_args.args == (
            "get",
            f"{github_app.API_URL}/installation/repositories",
        )
        job.refresh_from_db()
        assert job.fix_run_id is None
        if retryable:
            assert job.ending is None
            assert reads.issue_job_phase(job) == IssueJobPhase.MEASURING
        else:
            assert job.ending["code"] == "source_unreachable"
            assert reads.measuring_job(environment) is None

    def test_a_plan_limit_at_launch_ends_the_job_and_frees_the_environment(
        self, environment, issue, user, monkeypatch
    ):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

        with patch(
            "simulate.services.agent_fix_issue.launch_fix_run",
            side_effect=_out_of_credits(),
        ):
            assert jobs.advance_issue_job(str(job.id)) is True

        job.refresh_from_db()
        assert job.ending["code"] == "usage_limit"
        assert reads.measuring_job(environment) is None

    def test_a_missing_baseline_ends_the_job_without_checking_or_launching(
        self, environment, issue, user
    ):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
            baseline_run=None
        )

        with (
            patch.object(jobs, "check_tree") as check,
            patch.object(jobs, "launch_fix_run") as launch,
        ):
            assert jobs.advance_issue_job(str(job.id)) is True

        job.refresh_from_db()
        assert job.baseline_run_id is None
        assert job.ending["code"] == "issue_epoch_baseline_failed"
        assert job.fix_run_id is None
        check.assert_not_called()
        launch.assert_not_called()

    def test_a_baseline_that_did_not_finish_is_not_could_not_reproduce(
        self, environment, issue, user
    ):
        job = self._measuring(
            environment, issue, user, state="failed", held={"refunded": True}
        )

        assert jobs.advance_issue_job(str(job.id)) is True

        job.refresh_from_db()
        assert job.ending["code"] == "issue_epoch_baseline_failed"

    def test_a_baseline_where_nothing_failed_could_not_reproduce(
        self, environment, issue, user
    ):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": True}
        )

        assert jobs.advance_issue_job(str(job.id)) is True

        job.refresh_from_db()
        assert job.ending["code"] == "fix_targets_passed"
        assert job.fix_run_id is None

    def test_a_baseline_failing_only_in_the_test_split_has_nothing_to_learn_from(
        self, environment, issue, user
    ):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )
        _locked_version(job.baseline_run, test=KEYS)

        assert jobs.advance_issue_job(str(job.id)) is True

        job.refresh_from_db()
        assert job.ending["code"] == "fix_targets_all_test"
        assert job.fix_run_id is None

    def test_one_failing_case_in_the_test_split_ends_the_job(
        self, environment, issue, user
    ):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )
        _receipts(
            job.baseline_run,
            {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}},
        )
        _locked_version(job.baseline_run, test=[KEYS[0]], train=[KEYS[1]])

        assert jobs.advance_issue_job(str(job.id)) is True

        job.refresh_from_db()
        assert job.ending["code"] == "fix_targets_all_test"

    def test_a_passing_test_split_case_is_not_protected(self, environment, issue, user):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )
        _receipts(
            job.baseline_run,
            {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}},
        )
        _locked_version(job.baseline_run, test=[KEYS[1]], train=[KEYS[0]])

        with patch(
            "simulate.services.agent_fix_issue.launch_fix_run",
            side_effect=HostedHarnessError("stop", "Stop", status_code=422),
        ) as launch:
            jobs.advance_issue_job(str(job.id))

        assert launch.call_args.kwargs["protected_scenario_keys"] == []

    def test_a_launch_that_keeps_failing_ends_on_the_job_s_clock(
        self, environment, issue, user
    ):
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.baseline_run_id).update(
            created_at=timezone.now() - timedelta(hours=13)
        )

        with patch(
            "simulate.services.agent_fix_issue.launch_fix_run",
            side_effect=HostedHarnessError(
                "fix_traces_unreadable", "later", retryable=True
            ),
        ):
            assert jobs.advance_issue_job(str(job.id)) is True

        job.refresh_from_db()
        assert job.ending["code"] == "issue_epoch_timed_out"

    def test_a_baseline_still_running_waits(self, environment, issue, user):
        job = self._measuring(
            environment, issue, user, state="running", held={"refunded": False}
        )

        assert jobs.advance_issue_job(str(job.id)) is False

    def test_another_issue_s_baseline_holds_the_environment(
        self, environment, issue, user, source_run
    ):
        # Finished but not launched from yet: the job still holds the environment.
        job = self._measuring(
            environment, issue, user, state="completed", held={"refunded": False}
        )

        refused = launch_blocker(source_run)

        assert refused is not None and refused.code == "issue_epoch_measuring"
        # The launch form links that issue, as the issue's own refusal does.
        assert refused.details == {"cluster_id": issue.cluster_id}
        assert launch_options(source_run).blocked.cluster_id == issue.cluster_id
        job.refresh_from_db()
        assert launch_blocker(job.baseline_run) is None


class TestStop:
    def test_before_run_epoch_the_import_is_discarded(self, environment, issue, user):
        job, _case = _in_review(environment, issue, user)

        jobs.stop_issue_job(job)

        job.refresh_from_db()
        assert job.ending == {"code": "stopped", "message": "Stopped"}
        assert EvidenceImport.all_objects.get(id=job.evidence_import_id).deleted

    def test_a_stop_that_fails_part_way_can_be_asked_again(
        self, environment, issue, user
    ):
        job, _case = _in_review(environment, issue, user)

        with (
            patch(
                "simulate.services.agent_fix_issue.discard_evidence_import",
                side_effect=RuntimeError("storage blip"),
            ),
            pytest.raises(RuntimeError),
        ):
            jobs.stop_issue_job(job)

        job.refresh_from_db()
        assert job.ending is None
        jobs.stop_issue_job(job)
        job.refresh_from_db()
        assert job.ending["code"] == "stopped"

    def test_a_measuring_baseline_is_canceled(
        self, environment, issue, user, boundaries
    ):
        job, _case = _in_review(environment, issue, user)
        baseline = _run(environment, key="baseline-stop", state="running")
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
            baseline_run=baseline
        )
        job.refresh_from_db()

        jobs.stop_issue_job(job)

        baseline.refresh_from_db()
        assert baseline.cancel_reason == "user_canceled"
        boundaries.cancel.assert_called_once_with(str(baseline.id))

    def test_a_baseline_its_workflow_cannot_be_told_of_is_canceled_at_the_gateway(
        self, environment, issue, user, boundaries
    ):
        job, _case = _in_review(environment, issue, user)
        baseline = _run(environment, key="baseline-unreachable", state="running")
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
            baseline_run=baseline
        )
        job.refresh_from_db()
        boundaries.cancel.side_effect = RuntimeError("temporal is unreachable")

        with patch("simulate.services.agent_fix_issue.HostedHarnessGateway") as gateway:
            jobs.stop_issue_job(job)

        (canceled,) = gateway.return_value.cancel.call_args.args
        assert canceled.id == baseline.id
        assert gateway.return_value.cancel.call_args.kwargs == {
            "reason": "user_canceled"
        }
        job.refresh_from_db()
        assert job.ending["code"] == "stopped"

    def test_a_stop_whose_cancels_both_fail_still_ends_the_job(
        self, environment, issue, user, boundaries
    ):
        job, _case = _in_review(environment, issue, user)
        baseline = _run(environment, key="baseline-both-fail", state="running")
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
            baseline_run=baseline
        )
        job.refresh_from_db()
        boundaries.cancel.side_effect = RuntimeError("temporal is unreachable")

        with patch("simulate.services.agent_fix_issue.HostedHarnessGateway") as gateway:
            gateway.return_value.cancel.side_effect = RuntimeError("gateway is down")
            stopped = jobs.stop_issue_job(job)

        assert stopped.ending["code"] == "stopped"
        gateway.return_value.cancel.assert_called_once()

    def test_stopping_again_cancels_a_baseline_the_first_stop_left_running(
        self, environment, issue, user, boundaries
    ):
        job, _case = _in_review(environment, issue, user)
        baseline = _run(environment, key="baseline-again", state="running")
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
            baseline_run=baseline, ending=jobs.STOPPED.model_dump()
        )
        job.refresh_from_db()

        jobs.stop_issue_job(job)

        baseline.refresh_from_db()
        assert baseline.cancel_reason == "user_canceled"
        boundaries.cancel.assert_called_once_with(str(baseline.id))

    def test_a_started_epoch_stops_on_its_own_page(
        self, environment, issue, user, source_run
    ):
        job, _case = _in_review(environment, issue, user)
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(
            fix_run=_fix_run(source_run)
        )
        job.refresh_from_db()

        with pytest.raises(HostedHarnessError) as refused:
            jobs.stop_issue_job(job)

        assert refused.value.code == "issue_epoch_launched"


class TestApi:
    @pytest.mark.parametrize("size", [1, 100])
    def test_launched_page_reads_only_the_latest_visible_jobs(
        self,
        size,
        environment,
        project,
        source_run,
        auth_client,
        django_assert_max_num_queries,
        record_property,
    ):
        expected = {}
        for index in range(size):
            issue = _issue(project, f"page-{index}")
            source = _issue(
                project, f"retired-{index}", deleted=True, redirect_to=issue
            )
            _job(environment, _import(environment, issue, []))
            first = _fix_run(source_run, state=AgentFixRun.State.FAILED)
            retry = _fix_run(
                source_run, state=AgentFixRun.State.FAILED, retried_from=first
            )
            job = _job(environment, _import(environment, source, []), fix_run=first)
            url = f"https://example.test/pulls/{index}"
            AgentFixCandidate.objects.create(
                fix_run=retry,
                attempt=1,
                agent_version_id=retry.base_agent_version_id,
                outcome=AgentFixCandidate.Outcome.WINNER,
                pull_request_url=url,
            )
            expected[issue.cluster_id] = (
                str(job.id),
                str(retry.id),
                (index + 1) * 2,
                url,
            )

        with patch.object(
            AgentFixIssueJob, "from_db", wraps=AgentFixIssueJob.from_db
        ) as load:
            with django_assert_max_num_queries(9) as queries:
                response = auth_client.get(
                    f"{ISSUES}/", {"cluster_ids": ",".join(expected)}
                )
        assert response.status_code == 200, response.content
        assert {
            r["cluster_id"]: (
                r["job"]["id"],
                r["job"]["epoch"]["id"],
                r["job"]["epoch"]["number"],
                r["job"]["epoch"]["pull_request_url"],
            )
            for r in response.json()["results"]
        } == expected
        record_property("status_page_queries", len(queries))
        assert load.call_count == size

    def test_newer_job_outside_the_visible_environments_does_not_hide_a_visible_job(
        self, environment, issue, user, workspace, storage
    ):
        visible = _job(environment, _import(environment, issue, []))
        other = _environment(user, workspace, "other-environment", storage)
        _job(other, _import(other, issue, []))
        page = reads.issue_status_page([issue], _mine(environment))
        assert page[issue.id]["id"] == visible.id
        HostedHarnessJob.no_workspace_objects.filter(pk=environment.pk).update(
            deleted=True
        )
        assert reads.issue_status_page([issue], _mine(environment)) == {}

    def test_the_first_plan_names_no_environment(self, auth_client, environment, issue):
        traces = _members(issue, 3)

        with _roots(_sdk(traces)):
            response = auth_client.get(
                f"{ISSUES}/plan/",
                {"cluster_id": issue.cluster_id, "project_id": str(issue.project_id)},
            )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["environment"] is None and body["ship"] is None
        # One of the caller's environments can run it: the person picks it.
        assert body["blocked"]["code"] == "environment_not_picked"
        assert [one["member_id"] for one in body["sample"]["picks"]] == traces
        assert body["defaults"]["budget_credits"] > 0

    def test_a_plan_with_no_environment_to_run_on_says_build_one(
        self, auth_client, environment, issue
    ):
        traces = _members(issue, 3)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            deleted=True
        )

        with _roots(_sdk(traces)):
            body = auth_client.get(
                f"{ISSUES}/plan/",
                {"cluster_id": issue.cluster_id, "project_id": str(issue.project_id)},
            ).json()

        assert body["environment"] is None
        assert body["blocked"]["code"] == "environment_none"

    @pytest.mark.parametrize(
        ("built", "state", "extending", "rebuilding", "code"),
        [
            (False, "running", False, False, "environment_not_built"),
            (False, "failed", False, False, "environment_build_failed"),
            (False, "canceled", False, False, "environment_build_failed"),
            (True, "failed", False, False, "environment_update_failed"),
            # More scenarios run the environment again: its state says so.
            (True, "queued", True, False, "environment_updating"),
            (True, "completed", False, True, "environment_updating"),
            # A settled environment's leftover extend marker holds nothing up.
            (True, "completed", True, False, None),
            (True, "completed", False, False, None),
        ],
    )
    def test_the_plan_says_why_the_environment_cannot_take_an_epoch_yet(
        self,
        auth_client,
        environment,
        issue,
        built,
        state,
        extending,
        rebuilding,
        code,
    ):
        traces = _members(issue, 3)
        meta = {"scenario_extend": {"target_count": 9}} if extending else {}
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            state=state,
            payload={
                **environment.payload,
                "metadata": {**(environment.payload.get("metadata") or {}), **meta},
            },
            **({} if built else {"environment_version": None}),
        )
        refuse = patch(
            "simulate.services.harness_versioning.drafts.require_no_rebuild",
            side_effect=HostedHarnessError("rebuild_running", "busy", status_code=409),
        )

        with _roots(_sdk(traces)), refuse if rebuilding else nullcontext():
            body = auth_client.get(
                f"{ISSUES}/plan/",
                {
                    "cluster_id": issue.cluster_id,
                    "project_id": str(issue.project_id),
                    "environment_id": str(environment.id),
                },
            ).json()

        assert (body["blocked"] or {}).get("code") == code

    def test_the_plan_says_how_the_winner_ships_before_any_run(
        self, auth_client, environment, issue
    ):
        traces = _members(issue, 3)
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            source_kind="github",
            source={"repository": "acme/agent", "ref": "refs/heads/main"},
            agent_payload={"source_access": {"installation_id": "42"}},
        )
        connection = _connect_github(
            environment.organization_id, environment.workspace_id, "42"
        )

        with _roots(_sdk(traces)):
            body = auth_client.get(
                f"{ISSUES}/plan/",
                {
                    "cluster_id": issue.cluster_id,
                    "project_id": str(issue.project_id),
                    "environment_id": str(environment.id),
                },
            ).json()

        # No run has checked a commit out yet, so none is asked for.
        assert body["ship"] == {"path": "pull_request", "blocked": None}

        connection.delete()
        with _roots(_sdk(traces)):
            after = auth_client.get(
                f"{ISSUES}/plan/",
                {
                    "cluster_id": issue.cluster_id,
                    "project_id": str(issue.project_id),
                    "environment_id": str(environment.id),
                },
            ).json()

        assert after["ship"]["path"] == "pull_request"
        assert after["ship"]["blocked"]["code"] == "github_installation_not_connected"
        assert "download the patch instead" not in after["ship"]["blocked"]["message"]

    def _plan(self, auth_client, issue, environment=None):
        traces = _members(issue, 3)
        query = {"cluster_id": issue.cluster_id, "project_id": str(issue.project_id)}
        if environment is not None:
            query["environment_id"] = str(environment.id)
        with _roots(_sdk(traces)):
            response = auth_client.get(f"{ISSUES}/plan/", query)
        assert response.status_code == 200, response.content
        return response.json()

    def _pickable(self, auth_client, environment):
        """The environment's row on the environments list the picker reads."""
        response = auth_client.get("/simulate/api/harness-environments/")
        assert response.status_code == 200, response.content
        rows = {row["id"]: row for row in response.json()["results"]}
        return rows[str(environment.id)]["epoch_pickable"]

    @staticmethod
    def _source(environment, kind, **columns):
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={**environment.payload, "source": {"kind": kind}}, **columns
        )
        environment.refresh_from_db()

    @pytest.mark.parametrize("kind", ["github", "archive"])
    def test_an_environment_made_before_agent_versions_is_listed_and_says_what_to_do(
        self, auth_client, environment, issue, kind
    ):
        # Completed with no versions at all, as one made before they were kept.
        self._source(environment, kind, agent_version=None, environment_version=None)

        assert self._pickable(auth_client, environment) is True
        body = self._plan(auth_client, issue, environment)

        assert body["blocked"]["code"] == "environment_agent_unversioned"
        assert body["ship"] is None
        # With none picked, it is one the person can pick.
        unpicked = self._plan(auth_client, issue)
        assert unpicked["blocked"]["code"] == "environment_not_picked"

    def test_an_only_environment_still_building_is_picked_then_said_to_be_building(
        self, auth_client, environment, issue
    ):
        self._source(
            environment,
            "github",
            state="running",
            agent_version=None,
            environment_version=None,
        )

        assert self._pickable(auth_client, environment) is True
        assert self._plan(auth_client, issue)["blocked"]["code"] == (
            "environment_not_picked"
        )
        picked = self._plan(auth_client, issue, environment)
        assert picked["blocked"]["code"] == "environment_not_built"

    @pytest.mark.parametrize("kind", ["provider", "remote"])
    def test_an_agent_epoch_cannot_change_is_not_listed_and_ships_nothing(
        self, auth_client, environment, issue, kind
    ):
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).update(source_kind="provider")
        self._source(environment, kind)

        assert self._pickable(auth_client, environment) is False
        picked = self._plan(auth_client, issue, environment)
        assert picked["blocked"]["code"] == "fix_agent_not_editable"
        assert picked["ship"] is None
        assert self._plan(auth_client, issue)["blocked"]["code"] == "environment_none"

    def test_the_status_read_spans_projects(
        self, auth_client, environment, issue, user
    ):
        job, _case = _in_review(environment, issue, user)
        other = Project.objects.create(
            name="Billing agent",
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        _issue(other, "S-OTHER-1")

        response = auth_client.get(
            f"{ISSUES}/", {"cluster_ids": f"{issue.cluster_id},S-OTHER-1"}
        )

        assert response.status_code == 200, response.content
        [result] = response.json()["results"]
        assert (result["cluster_id"], result["project_id"]) == (
            issue.cluster_id,
            str(issue.project_id),
        )
        assert (result["job"]["id"], result["job"]["phase"]) == (str(job.id), "review")

    def test_the_status_read_shows_a_job_of_an_issue_merged_four_times_over(
        self, auth_client, environment, issue, user
    ):
        job, _case = _in_review(environment, issue, user)
        live = _merged_four_times(issue)

        response = auth_client.get(f"{ISSUES}/", {"cluster_ids": live.cluster_id})

        assert response.status_code == 200, response.content
        [result] = response.json()["results"]
        assert (result["cluster_id"], result["job"]["id"]) == (
            live.cluster_id,
            str(job.id),
        )
        assert result["job"]["issue"]["cluster_id"] == live.cluster_id

    def test_the_detail_carries_the_review_and_the_form_s_defaults(
        self, auth_client, environment, issue, user
    ):
        job, case = _in_review(environment, issue, user)

        response = auth_client.get(f"{ISSUES}/{job.id}/")

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["phase"] == "review"
        assert [one["id"] for one in body["evidence_import"]["cases"]] == [str(case.id)]
        assert body["defaults"]["surfaces"]
        assert body["ending"] is None and body["epoch"] is None

    def test_an_epoch_names_the_issue_it_came_from(
        self, auth_client, environment, issue, source_run
    ):
        epoch = _fix_run(source_run)
        job = _job(environment, _import(environment, issue, ["t1"]), fix_run=epoch)

        response = auth_client.get(f"{RUNS}/{epoch.id}/")

        assert response.status_code == 200, response.content
        assert response.json()["issue"] == {
            "job_id": str(job.id),
            "cluster_id": issue.cluster_id,
            "project_id": str(issue.project_id),
            "title": "Refund quoted twice",
        }
        assert response.json()["from_issue"] is True

    @pytest.mark.parametrize("title", [None, ""])
    def test_an_issue_with_no_title_yet_reads_as_null(
        self, auth_client, environment, issue, source_run, title
    ):
        epoch = _fix_run(source_run)
        _job(environment, _import(environment, issue, ["t1"]), fix_run=epoch)
        TraceErrorGroup.objects.filter(id=issue.id).update(title=title)

        response = auth_client.get(f"{RUNS}/{epoch.id}/")

        assert response.status_code == 200, response.content
        assert response.json()["issue"]["title"] is None
        assert response.json()["from_issue"] is True

    def test_an_epoch_says_it_came_from_an_issue_once_the_issue_is_gone(
        self, auth_client, environment, issue, source_run
    ):
        epoch = _fix_run(source_run)
        made = _import(environment, issue, ["t1"])
        _job(
            environment,
            made,
            fix_run=epoch,
            sample=[
                {
                    "member_id": "t1",
                    "unit": "trace",
                    "source_id": "t1",
                    "reason": "latest",
                    "started_at": T0.isoformat(),
                }
            ],
        )
        # Deleting the issue leaves its import, with no issue (SET_NULL).
        EvidenceImport.objects.filter(id=made.id).update(source_issue=None)

        body = auth_client.get(f"{RUNS}/{epoch.id}/").json()

        assert body["issue"] is None
        assert body["from_issue"] is True

    def test_an_epoch_from_a_run_came_from_no_issue(self, auth_client, source_run):
        epoch = _fix_run(source_run)

        body = auth_client.get(f"{RUNS}/{epoch.id}/").json()

        assert body["issue"] is None
        assert body["from_issue"] is False

    def test_listing_more_issue_epochs_costs_no_more_queries(
        self, auth_client, environment, issue, source_run
    ):
        def add():
            epoch = _fix_run(source_run, state=AgentFixRun.State.READY)
            _job(environment, _import(environment, issue, ["t1"]), fix_run=epoch)

        def read():
            with CaptureQueriesContext(connection) as captured:
                response = auth_client.get(
                    f"{RUNS}/", {"environment_id": str(environment.id)}
                )
            assert response.status_code == 200, response.content
            assert all(one["from_issue"] for one in response.json()["results"])
            return len(captured.captured_queries)

        add()
        one = read()
        for _ in range(3):
            add()

        assert read() == one

    def test_the_environment_page_leaves_an_issue_import_alone(
        self, auth_client, environment, issue, user
    ):
        job, case = _in_review(environment, issue, user)
        base = f"/simulate/api/harness-environments/{environment.id}/evidence-imports"

        listed = auth_client.get(f"{base}/")
        discarded = auth_client.delete(f"{base}/{job.evidence_import_id}/")

        assert listed.status_code == 200, listed.content
        assert str(job.evidence_import_id) not in {one["id"] for one in listed.json()}
        assert discarded.status_code == 409, discarded.content
        assert discarded.json()["error"] == "evidence_import_of_issue"

    def test_the_suite_names_the_issue_a_scenario_came_from(
        self, auth_client, environment, issue
    ):
        made = _import(environment, issue, ["t1"], status="added")
        made.cases.update(scenario_key=KEYS[0])

        response = auth_client.get(
            f"/simulate/api/harness-environments/{environment.id}/versions/suite/"
            f"{environment.suite_version_id}/members/"
        )

        assert response.status_code == 200, response.content
        by_key = {one["scenario_key"]: one for one in response.json()}
        assert by_key[KEYS[0]]["issue_cluster_id"] == issue.cluster_id
        assert by_key[KEYS[1]]["issue_cluster_id"] is None

    @pytest.mark.parametrize("elsewhere", ["workspace", "organization"])
    def test_another_workspace_or_organization_reaches_nothing(
        self, auth_client, environment, issue, user, organization, elsewhere
    ):
        job, case = _in_review(environment, issue, user)
        owner = (
            organization
            if elsewhere == "workspace"
            else Organization.objects.create(name="Other org")
        )
        other = Workspace.no_workspace_objects.create(
            name="Other workspace",
            organization=owner,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        moved = {"organization_id": owner.id, "workspace_id": other.id}
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(**moved)
        Project.no_workspace_objects.filter(id=issue.project_id).update(**moved)
        EvidenceImport.no_workspace_objects.filter(id=job.evidence_import_id).update(
            **moved
        )
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(**moved)
        named = {"cluster_id": issue.cluster_id, "project_id": str(issue.project_id)}

        planned = auth_client.get(f"{ISSUES}/plan/", named)
        read = auth_client.get(f"{ISSUES}/{job.id}/")
        ran = auth_client.post(
            f"{ISSUES}/{job.id}/run/",
            {"case_ids": [str(case.id)], "surfaces": ["prompt"], "budget_credits": 500},
            format="json",
        )
        stopped = auth_client.post(f"{ISSUES}/{job.id}/stop/", {}, format="json")
        listed = auth_client.get(f"{ISSUES}/", {"cluster_ids": issue.cluster_id})

        assert [one.status_code for one in (planned, read, ran, stopped)] == [
            404
        ] * 4, [one.content for one in (planned, read, ran, stopped)]
        assert listed.status_code == 200, listed.content
        assert listed.json()["results"] == []
        job.refresh_from_db()
        assert (job.ending, job.baseline_run_id) == (None, None)

    def test_a_caller_with_no_workspace_is_told_of_another_s_epoch_without_its_id(
        self, api_client, environment, issue, user, organization
    ):
        # A caller with no workspace reads every project of its organization, but
        # opens only the environments that have no workspace either.
        job, _case = _in_review(environment, issue, user)
        other = Workspace.no_workspace_objects.create(
            name="Other workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        moved = {"workspace_id": other.id}
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(**moved)
        Project.no_workspace_objects.filter(id=issue.project_id).update(**moved)
        EvidenceImport.no_workspace_objects.filter(id=job.evidence_import_id).update(
            **moved
        )
        AgentFixIssueJob.no_workspace_objects.filter(id=job.id).update(**moved)
        api_client.force_authenticate(user=user)

        with _roots({}):
            planned = api_client.get(
                f"{ISSUES}/plan/",
                {"cluster_id": issue.cluster_id, "project_id": str(issue.project_id)},
            )
        read = api_client.get(f"{ISSUES}/{job.id}/")

        assert planned.status_code == 200, planned.content
        body = planned.json()
        assert body["open_job_id"] is None
        assert body["blocked"] == {
            "code": "issue_epoch_open",
            "message": reads.OPEN_ELSEWHERE,
        }
        assert read.status_code == 404, read.content

    def test_plan_returns_retryable_503_when_clickhouse_is_unavailable(
        self, auth_client, environment, issue
    ):
        from tracer.services.clickhouse.client import CHError

        traces = _members(issue, 2)
        with _roots(_sdk(traces)) as reader:
            reader.return_value.trace_units.side_effect = CHError("unavailable")
            response = auth_client.get(
                f"{ISSUES}/plan/",
                {"cluster_id": issue.cluster_id, "project_id": str(issue.project_id)},
            )

        assert response.status_code == 503, response.content
        body = response.json()
        assert body["error"] == "fix_traces_unreadable"
        assert body["retryable"] is True

    def test_plan_serializes_blank_issue_title_as_null(
        self, auth_client, environment, project
    ):
        blank_issue = _issue(project, f"S-API-BLANK-{uuid.uuid4().hex[:6]}")
        TraceErrorGroup.objects.filter(id=blank_issue.id).update(title="")
        traces = _members(blank_issue, 2)

        with _roots(_sdk(traces)):
            response = auth_client.get(
                f"{ISSUES}/plan/",
                {
                    "cluster_id": blank_issue.cluster_id,
                    "project_id": str(blank_issue.project_id),
                },
            )

        assert response.status_code == 200, response.content
        assert response.json()["issue"]["title"] is None
        blank_issue.refresh_from_db()
        assert blank_issue.title == ""

    def test_identical_repeat_run_api_returns_202(
        self,
        auth_client,
        environment,
        issue,
        user,
        boundaries,
        django_capture_on_commit_callbacks,
    ):
        job, case = _in_review(environment, issue, user)
        payload = {
            "case_ids": [str(case.id)],
            "surfaces": ["prompt"],
            "budget_credits": 500,
        }
        with _roots({}), django_capture_on_commit_callbacks(execute=True):
            first = auth_client.post(f"{ISSUES}/{job.id}/run/", payload, format="json")
            second = auth_client.post(f"{ISSUES}/{job.id}/run/", payload, format="json")

        assert first.status_code == 202, first.content
        assert second.status_code == 202, second.content
        assert second.json()["id"] == first.json()["id"]
        assert boundaries.dispatch.call_count == 1
        assert boundaries.workflow.call_count == 1

    @pytest.mark.parametrize(
        ("sent", "usd"), [(50, 0.5), (250, 2.5), (1229, 12.29), (1500, 15)]
    )
    def test_a_budget_in_cent_credits_starts_the_epoch_with_its_cents(
        self,
        auth_client,
        environment,
        issue,
        user,
        boundaries,
        temporal,
        django_capture_on_commit_callbacks,
        sent,
        usd,
    ):
        job, case = _in_review(environment, issue, user)
        payload = {
            "case_ids": [str(case.id)],
            "surfaces": ["prompt"],
            "budget_credits": sent,
        }

        with _roots({}), django_capture_on_commit_callbacks(execute=True):
            started, repeated = (
                auth_client.post(
                    f"{ISSUES}/{job.id}/run/",
                    payload,
                    format="json",
                    HTTP_X_FI_CREDIT_UNIT="",
                )
                for _ in range(2)
            )

        assert started.status_code == 202, started.content
        assert repeated.status_code == 202, repeated.content
        job.refresh_from_db()
        assert job.launch["budget_credits"] == usd

        _receipts(job.baseline_run, {case.scenario_key: {"refunded": False}})
        HostedHarnessJob.no_workspace_objects.filter(id=job.baseline_run_id).update(
            state="completed"
        )
        with django_capture_on_commit_callbacks(execute=True):
            assert jobs.advance_issue_job(str(job.id)) is True
        job.refresh_from_db()
        assert job.fix_run.request["budget_usd"] == usd


def test_the_pull_request_links_the_issue(environment, issue, source_run, settings):
    from simulate.services.agent_fix_github import _issue_link

    settings.FRONTEND_BASE_URL = "https://app.test"
    epoch = _fix_run(source_run)
    _job(environment, _import(environment, issue, ["t1"]), fix_run=epoch)
    candidate = MagicMock(fix_run=epoch, fix_run_id=epoch.id)

    assert _issue_link(candidate) == (
        f"Run from Error Feed issue [{issue.cluster_id}]"
        f"(https://app.test/dashboard/error-feed/{issue.cluster_id})."
    )


@pytest.fixture
def source_run(environment):
    """A finished run of the environment's two scenarios."""
    run = _run(environment)
    _receipts(run, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}})
    return run
