"""HTTP surface of Run Epoch from an Error Feed issue: the plan, the job from the issue's
traces to a running epoch, and each issue's newest job. The issue page and the `fi` CLI
read the same routes."""

from uuid import UUID

from django.db import transaction
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from simulate.models import AgentFixIssueJob, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix_issue import IssueLaunch
from simulate.selectors.agent_fix import ship_readiness
from simulate.selectors.agent_fix_issue import (
    OPEN_ELSEWHERE,
    can_open,
    default_environment,
    environment_blocker,
    issue_diagnosis,
    issue_fit_warnings,
    issue_job_view,
    issue_mechanism,
    issue_rca,
    issue_sample,
    issue_scenarios,
    issue_scenarios_max,
    issue_status_page,
    issue_view,
    launch_defaults,
    linked_agent_for_project,
    open_job,
    requested_issue,
    unpicked_blocker,
)
from simulate.selectors.agent_fix_outside import (
    import_readable,
    resolve_import_readable,
)
from simulate.selectors.evidence_import import SessionTraces, evidence_project
from simulate.selectors.held_back import coding_agent_reader
from simulate.serializers.agent_fix import AgentFixIssueRunSerializer
from simulate.serializers.agent_fix_issue import (
    AgentFixIssueCreateSerializer,
    AgentFixIssueJobDetailSerializer,
    AgentFixIssuePlanQuerySerializer,
    AgentFixIssuePlanSerializer,
    AgentFixIssueStatusListSerializer,
    AgentFixIssueStatusQuerySerializer,
)
from simulate.services.agent_fix_agents import pickable_kind
from simulate.services.agent_fix_issue import (
    create_issue_job,
    run_issue_job,
    stop_issue_job,
)
from simulate.services.harness_environment import environment_name
from simulate.services.harness_provider import request_organization, scope_jobs
from simulate.services.harness_verify import preview_required_held_back
from simulate.services.hosted_harness_ingress import _public_base_url
from simulate.services.run_limit_unit import (
    CallersCreditUnitMixin,
    credit_unit_context,
)
from simulate.views import epoch_agent_answers
from simulate.views.agent_fix import _error_response, _not_found
from tfc.ee_gating import EEFeature, check_ee_feature
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import EmptyRequestSerializer
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.utils.workspace_scope import project_queryset_for_request


class AgentFixIssueJobViewSet(CallersCreditUnitMixin, viewsets.ViewSet):
    """Run Epoch from an Error Feed issue: plan it, start it from the picked traces,
    follow it, run it after the review, and stop it before its epoch starts."""

    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        check_ee_feature(
            EEFeature.FIX_MY_AGENT, org_id=str(request_organization(request).id)
        )

    def handle_exception(self, exc):
        return _error_response(exc) or super().handle_exception(exc)

    def _environments(self, request):
        return scope_jobs(
            HostedHarnessJob.no_workspace_objects.filter(
                organization=request_organization(request),
                deleted=False,
                environment__isnull=True,
            ),
            request,
        )

    def _project(self, request, project_id) -> Project | None:
        project: Project | None = (
            project_queryset_for_request(request).filter(id=project_id).first()
        )
        return project

    def _issue(self, request, data):
        project = self._project(request, data["project_id"])
        return requested_issue(data["cluster_id"], project) if project else None

    def _environment(self, request, environment_id, issue) -> HostedHarnessJob | None:
        """The caller's environment that may take evidence from the issue's project."""
        environment: HostedHarnessJob | None = (
            self._environments(request).filter(id=environment_id).first()
        )
        if environment is None or not evidence_project(
            project_queryset_for_request(request), environment, issue.project_id
        ):
            return None
        return environment

    def _job(self, request, pk) -> AgentFixIssueJob | None:
        try:
            job_id = UUID(str(pk))
        except (TypeError, ValueError):
            return None
        return (
            AgentFixIssueJob.no_workspace_objects.filter(
                id=job_id, environment__in=self._environments(request)
            )
            .select_related(
                "environment",
                "evidence_import__source_issue__project",
                "baseline_run",
                "fix_run",
            )
            .first()
        )

    def _detail(
        self,
        request,
        pk,
        status_code: int = status.HTTP_200_OK,
        *,
        traces: SessionTraces | None = None,
    ) -> Response:
        """The job as its detail reads it now, or not found. ``traces``: what Observe
        said before the call stored anything (_asked)."""
        job = self._job(request, pk)
        if job is None:
            missing: Response = _not_found()
            return missing
        if traces is None:
            traces = SessionTraces(job.environment_id)
        readable = import_readable(
            request, job.environment, job.evidence_import, traces=traces
        )
        return self._shown(request, job, readable, traces, status_code)

    def _shown(
        self,
        request,
        job: AgentFixIssueJob,
        readable: frozenset[str] | None,
        traces: SessionTraces,
        status_code: int,
    ) -> Response:
        """The job's detail, its import read with ``readable`` (import_readable); an
        agent's import is redacted and in short."""
        agent = epoch_agent_answers.from_agent(request)
        view = issue_job_view(
            job, detail=True, readable=readable, traces=traces, redacted=agent
        )
        data = AgentFixIssueJobDetailSerializer(view).data
        if agent:
            data["evidence_import"] = epoch_agent_answers.evidence_import(
                data["evidence_import"]
            )
        return Response(data, status=status_code)

    def _asked(self, request, job: AgentFixIssueJob) -> SessionTraces:
        """Observe asked now, before a call stores anything, what the detail answering
        it asks (resolve_import_readable): a call refused because Observe cannot say
        which session a trace is in stores nothing."""
        traces = SessionTraces(job.environment_id)
        resolve_import_readable(request, job.environment, job.evidence_import, traces)
        return traces

    @validated_request(
        query_serializer=AgentFixIssuePlanQuerySerializer,
        responses={200: AgentFixIssuePlanSerializer},
    )
    @action(detail=False, methods=["get"])
    def plan(self, request):
        """What Run Epoch on an issue shows before anything is drafted: the environment,
        a sample of the issue's traces with why each was picked, and the launch form's
        defaults. It reads the picked traces' roots once, and calls no model."""
        data = request.validated_query_data
        issue = self._issue(request, data)
        if issue is None:
            return _not_found()
        if "environment_id" in data:
            environment = self._environment(request, data["environment_id"], issue)
            if environment is None:
                return _not_found()
        else:
            environment = default_environment(
                issue.project, self._environments(request)
            )
        blocked = (
            environment_blocker(environment)
            if environment
            else unpicked_blocker(self._environments(request))
        )
        refusal = (
            {"code": blocked.code, "message": blocked.message} if blocked else None
        )
        # The baseline runs the environment's default version, from a run to come; an
        # environment with no agent version yet has none to ship.
        ship = (
            ship_readiness(environment.agent_version_id, None)
            if environment and environment.agent_version_id
            else None
        )
        held = open_job(issue)
        shown = held if held and can_open(held, self._environments(request)) else None
        if held is not None and shown is None:
            # An epoch the caller cannot open holds the issue: nothing drafts here.
            refusal = {"code": "issue_epoch_open", "message": OPEN_ELSEWHERE}
        linked_agent = linked_agent_for_project(issue.project)
        sample = issue_sample(issue, environment)
        mechanism = issue_mechanism(issue)
        plan = {
            "issue": issue_view(issue),
            "environment": {"id": environment.id, "name": environment_name(environment)}
            if environment
            else None,
            "blocked": refusal,
            "sample": sample.model_dump(mode="json"),
            "open_job_id": shown.id if shown else None,
            "issue_scenarios": {
                "held": len(issue_scenarios(environment)),
                "limit": issue_scenarios_max(),
            }
            if environment
            else None,
            "defaults": launch_defaults(environment),
            "ship": ship.model_dump(mode="json") if ship else None,
            "project_linked": linked_agent is not None,
            "linked_agent": linked_agent,
            "agent_editable": (
                pickable_kind(environment) is not None
                if environment is not None
                else bool(linked_agent and linked_agent["editable"])
            ),
            "diagnosis": issue_diagnosis(issue, mechanism=mechanism),
            # The root-cause analysis's proposed fix only: its synthesis reaches the
            # epoch's request at launch, never the browser.
            "rca_fix": issue_rca(issue)["fix"],
            "fit_warnings": issue_fit_warnings(
                issue, environment, sample, mechanism=mechanism
            ),
        }
        return Response(AgentFixIssuePlanSerializer(plan).data)

    @validated_request(
        query_serializer=AgentFixIssueStatusQuerySerializer,
        responses={200: AgentFixIssueStatusListSerializer},
    )
    def list(self, request):
        """Each named issue's newest job, for the issue list's epoch icon: one call per
        page of issues. Without ``project_id`` the ids are read in every project the
        caller may read, so a page across projects is one call too; each result names
        its project."""
        data = request.validated_query_data
        projects = project_queryset_for_request(request)
        if "project_id" in data:
            projects = projects.filter(id=data["project_id"])
        issues = list(
            TraceErrorGroup.objects.filter(
                cluster_id__in=data["cluster_ids"],
                project__in=projects,
                target_type="error_feed",
            )
        )
        jobs = issue_status_page(issues, self._environments(request))
        results = [
            {
                "cluster_id": issue.cluster_id,
                "project_id": issue.project_id,
                "job": jobs[issue.id],
            }
            for issue in issues
            if jobs.get(issue.id)
        ]
        return Response(AgentFixIssueStatusListSerializer({"results": results}).data)

    @validated_request(
        request_serializer=AgentFixIssueCreateSerializer,
        responses={201: AgentFixIssueJobDetailSerializer},
        reject_unknown_fields=True,
    )
    def create(self, request):
        """Start Run Epoch from an issue: import the picked traces as evidence for the
        environment and ask its builder to draft them. One builder turn, billed as
        authoring credits."""
        data = request.validated_data
        issue = self._issue(request, data)
        if issue is None:
            return _not_found()
        environment = self._environment(request, data["environment_id"], issue)
        if environment is None:
            return _not_found()
        restricted = coding_agent_reader(request) is not None
        if restricted:
            # Its cases must join the cases shown to it (import_readable), which
            # needs a suite version: refused before anything is imported, drafted
            # or marked.
            preview_required_held_back(environment)
        traces = SessionTraces(environment.id)
        with transaction.atomic():
            # The job and the cases its reply shows are stored together, and its
            # drafting is scheduled only once both are: one refused because Observe
            # cannot say which session a trace is in (import_readable) stores
            # neither. ``traces`` is preloaded before the environment row lock.
            created = create_issue_job(
                issue,
                environment=environment,
                environments=self._environments(request),
                member_ids=list(data["member_ids"]),
                user=request.user,
                endpoint_base_url=_public_base_url(request),
                diagnosis_override=data.get("diagnosis_override"),
                traces=traces if restricted else None,
            )
            job = self._job(request, created.id)
            if job is None:
                missing: Response = _not_found()
                return missing
            readable = import_readable(
                request, job.environment, job.evidence_import, traces=traces
            )
        return self._shown(request, job, readable, traces, status.HTTP_201_CREATED)

    @validated_request(responses={200: AgentFixIssueJobDetailSerializer})
    def retrieve(self, request, pk=None):
        return self._detail(request, pk)

    @validated_request(
        request_serializer=AgentFixIssueRunSerializer,
        responses={202: AgentFixIssueJobDetailSerializer},
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    @action(detail=True, methods=["post"])
    def run(self, request, pk=None):
        """Run Epoch after the review: the kept drafts join the environment's suite, and
        the current version runs on the kept scenarios. The epoch starts from that run
        once it finishes."""
        job = self._job(request, pk)
        if job is None:
            return _not_found()
        data = request.validated_data
        case_ids = [str(one) for one in data["case_ids"]]
        launch = IssueLaunch(
            surfaces=data["surfaces"],
            locked_paths=data["locked_paths"],
            budget_credits=data["budget_credits"],
            max_minutes=data.get("max_minutes"),
            allowed_models=data.get("allowed_models"),
            reply_latency_margin_pct=data.get("reply_latency_margin_pct"),
            cost_margin_pct=data.get("cost_margin_pct"),
            cost_limit_usd=data.get("cost_limit_usd"),
            diagnosis_override=data.get("diagnosis_override"),
            notify_user_ids=([str(request.user.id)] if data.get("notify_me") else []),
            proposer_model=data.get("proposer_model"),
        )
        traces = self._asked(request, job)
        run_issue_job(job, case_ids=case_ids, launch=launch, user=request.user)
        return self._detail(request, pk, status.HTTP_202_ACCEPTED, traces=traces)

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: AgentFixIssueJobDetailSerializer},
    )
    @action(detail=True, methods=["post"])
    def stop(self, request, pk=None):
        """Stop before the epoch starts: drafting is dropped, or the baseline canceled.
        A started epoch stops on its own route."""
        job = self._job(request, pk)
        if job is None:
            return _not_found()
        # Stopped first, unlike the other writes (_asked): a stop reads nothing of
        # Observe and must take effect while Observe cannot answer. Only the reply
        # is then refused (503), and its read marks nothing; asking again is safe.
        stop_issue_job(job)
        return self._detail(request, pk)
