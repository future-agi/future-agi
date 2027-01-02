"""HTTP surface of "Fix my agent": the user's runs, and the engine's calls from its sandbox."""

from contextlib import contextmanager
from typing import Any
from uuid import UUID

from django.conf import settings
from django.db.models import Q
from django.http import HttpResponse
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from pydantic import ValidationError as PydanticValidationError
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.negotiation import BaseContentNegotiation
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import is_browser_session
from simulate.authentication import AgentFixEngineAuthentication
from simulate.models import AgentFixCandidate, AgentFixRun, HostedHarnessJob
from simulate.pydantic_schemas.agent_fix import (
    CandidateCreated,
    CheckRunRequest,
    EngineReport,
)
from simulate.selectors.agent_fix import (
    check_run_status,
    engine_brief,
    epoch_counts,
    epoch_environments,
    fix_lineage,
    fix_runs_for_list,
    fix_runs_for_read,
    launch_options,
    listed_epochs,
    scenario_results,
)
from simulate.selectors.agent_fix_issue import jobs_of_epochs
from simulate.selectors.agent_fix_outside import (
    attempt_verdict,
    cases_readable,
    coding_agent_brief,
    epoch_cases,
    fix_runs_for_verdict,
    hidden_launch_options,
    run_held_back,
)
from simulate.selectors.agent_fix_verify import (
    collapse_verify_chains,
    is_verify_mode,
    must_pass_summary,
    preload_epoch_context,
    verify_chain,
    verify_options,
)
from simulate.selectors.agent_fix_wording import changes_line, stored_files
from simulate.selectors.held_back import coding_agent_key, coding_agent_reader
from simulate.selectors.runs import user_runs
from simulate.serializers.agent_fix import (
    AgentFixAttemptVerdictSerializer,
    AgentFixCandidateCreatedSerializer,
    AgentFixCandidateUploadSerializer,
    AgentFixCheckRunCancelRequestSerializer,
    AgentFixCheckRunCancelResponseSerializer,
    AgentFixCheckRunCreatedSerializer,
    AgentFixCheckRunRequestSerializer,
    AgentFixCodingAgentAttemptSerializer,
    AgentFixCodingAgentBriefQuerySerializer,
    AgentFixCodingAgentBriefSerializer,
    AgentFixCodingAgentChangesSerializer,
    AgentFixContinueSerializer,
    AgentFixDispositionSerializer,
    AgentFixEngineReportSerializer,
    AgentFixEngineStateSerializer,
    AgentFixLaunchOptionsQuerySerializer,
    AgentFixLaunchOptionsSerializer,
    AgentFixLaunchSerializer,
    AgentFixListQuerySerializer,
    AgentFixMakeDefaultSerializer,
    AgentFixNotifyResponseSerializer,
    AgentFixNotifySerializer,
    AgentFixPullRequestSerializer,
    AgentFixRecheckRequestSerializer,
    AgentFixRunDetailSerializer,
    AgentFixRunListSerializer,
    AgentFixRunSerializer,
    AgentFixShipSerializer,
    AgentFixVerifyCreateSerializer,
    AgentFixVerifyOptionsQuerySerializer,
    AgentFixVerifyOptionsSerializer,
)
from simulate.serializers.sandbox_logs import (
    SandboxLogQuerySerializer,
    SandboxLogResponseSerializer,
)
from simulate.services import agent_fix_engine, agent_fix_models
from simulate.services.agent_fix_github import open_pull_request
from simulate.services.agent_fix_notify import toggle_notify_fix_run
from simulate.services.agent_fix_outside import OutsideChanges, submit_outside_attempt
from simulate.services.agent_fix_runs import (
    continue_fix_run,
    launch_fix_run,
    make_candidate_default,
    request_stop,
    retry_fix_run,
    set_fix_run_disposition,
)
from simulate.services.agent_fix_verify import (
    start_recheck_fix_run,
    start_verify_change,
)
from simulate.services.harness_provider import (
    _usage_limit_response,
    declared_length_over,
    listed_environments,
    request_organization,
    scope_jobs,
)
from simulate.services.harness_usage import usage_limit_error
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.run_limit_unit import (
    CallersCreditUnitMixin,
    credit_unit_context,
)
from simulate.services.sandbox_logs import build_epoch_sandbox_logs
from simulate.views import epoch_agent_answers
from simulate.views.sandbox_logs import (
    filters_from_request,
    refuse_coding_agent_logs,
    sandbox_log_response,
)
from tfc.ee_gating import EEFeature, check_ee_feature
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    ApiErrorWithDetailsResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.async_views import AsyncAPIView
from tfc.utils.drf_hardening import SafeJSONParser as JSONParser
from tfc.utils.pagination import ExtendedPageNumberPagination


def _error_response(exc):
    if isinstance(exc, HostedHarnessError):
        headers = None
        retry_after = (exc.details or {}).get("retry_after_seconds")
        if exc.status_code == 429 and retry_after is not None:
            headers = {"Retry-After": str(retry_after)}
        return Response(exc.as_dict(), status=exc.status_code, headers=headers)
    if isinstance(exc, PydanticValidationError):
        # The fields stay in the details for a machine; the message is for a person.
        return _error_response(
            HostedHarnessError(
                "validation_error",
                "Some settings are not valid. Check them and try again.",
                status_code=400,
                details={
                    "fields": [
                        ".".join(str(part) for part in error["loc"])
                        for error in exc.errors()
                    ]
                },
            )
        )
    return _usage_limit_response(exc)


def _engine_error_response(exc):
    # The engine reads one error shape; a plan limit is named in it, apart from the fix's budget.
    return _error_response(usage_limit_error(exc) or exc)


def _not_found():
    return _error_response(
        HostedHarnessError("not_found", "Not found", status_code=404)
    )


# Multipart framing and an attempt's text fields, on top of its tree.
_ATTEMPT_FRAMING_BYTES = 1024 * 1024


def _tree_too_large(limit: int) -> HostedHarnessError:
    return HostedHarnessError(
        "fix_tree_too_large",
        f"The tree is too large. An attempt takes a tree of at most"
        f" {limit // (1024 * 1024)} MB.",
        status_code=413,
    )


def _needs_person() -> HostedHarnessError:
    return HostedHarnessError(
        "fix_override_needs_person",
        "A person decides whether to ship a candidate its checks refused. Open"
        " the Epoch in Future AGI to ship it.",
        status_code=403,
    )


@contextmanager
def _asks_no_agent_for_a_reason(request):
    """A refused candidate ships on a person's reason. An agent has none to give
    (_override_reason), so it is told who decides, not asked for one."""
    try:
        yield
    except HostedHarnessError as exc:
        if exc.code == "fix_override_reason_required" and (
            epoch_agent_answers.from_agent(request)
        ):
            raise _needs_person() from exc
        raise


class _FixRunPages(ExtendedPageNumberPagination):
    page_size = 25


def _expand_non_browser_suggested_targets(
    source_run: HostedHarnessJob,
    target_scenario_keys: list[str],
    protected_scenario_keys: list[str],
) -> list[str]:
    """Re-attach held-back suggested targets hidden from non-browser launch options.

    Non-browser callers (CLI, API key, MCP) receive launch-options with
    ``run_held_back`` stripped from ``suggested.target_scenario_keys``. When such a
    caller launches with that exact visible suggested set, expand it back to the
    full suggested targets so the Epoch reserves the same held-back split and avoids
    spurious variation generation, without exposing hidden keys in any response.
    """
    if not target_scenario_keys or source_run.environment is None:
        return target_scenario_keys
    options = launch_options(source_run)
    full_suggested = options.suggested.target_scenario_keys
    if not full_suggested:
        return target_scenario_keys
    hidden = run_held_back(source_run, options.scenarios)
    if not hidden:
        return target_scenario_keys
    visible_suggested = [key for key in full_suggested if key not in hidden]
    if not visible_suggested or set(target_scenario_keys) != set(visible_suggested):
        return target_scenario_keys
    protected = set(protected_scenario_keys)
    hidden_suggested = [
        key for key in full_suggested if key in hidden and key not in protected
    ]
    if not hidden_suggested:
        return target_scenario_keys
    return [key for key in full_suggested if key not in protected]


class AgentFixRunViewSet(CallersCreditUnitMixin, viewsets.ViewSet):
    """A user's epochs: start one from a finished run, follow it, stop it,
    and ship its winner: the environment's default, or a GitHub pull request."""

    permission_classes = [IsAuthenticated]
    # A coding agent's own attempts: not there at all, for any request, while the
    # deployment has them off.
    OUTSIDE_ATTEMPT_ACTIONS = frozenset(
        {"brief", "submit_attempt", "submit_changes", "verdict"}
    )

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if (
            self.action in self.OUTSIDE_ATTEMPT_ACTIONS
            and not settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED
        ):
            raise HostedHarnessError("not_found", "Not found", status_code=404)
        check_ee_feature(
            EEFeature.FIX_MY_AGENT, org_id=str(request_organization(request).id)
        )
        # Refused before the body is parsed: by the time the view runs, the whole
        # upload has been buffered.
        if self.action == "submit_attempt":
            limit = settings.AGENT_FIX_MAX_UPLOAD_BYTES
            if declared_length_over(request, limit + _ATTEMPT_FRAMING_BYTES):
                raise _tree_too_large(limit)
        if self.action == "submit_changes":
            limit = settings.AGENT_FIX_MAX_CHANGES_BYTES
            if declared_length_over(request, limit):
                raise HostedHarnessError(
                    "fix_changes_too_large",
                    f"The changed files are over {limit // (1024 * 1024)} MB. Send a"
                    " large or binary change with `fagi epoch submit` instead.",
                    status_code=413,
                )

    def handle_exception(self, exc):
        return _error_response(exc) or super().handle_exception(exc)

    def _jobs(self, request):
        jobs = scope_jobs(
            HostedHarnessJob.no_workspace_objects.filter(
                organization=request_organization(request), deleted=False
            ),
            request,
        )
        key = coding_agent_key(request)
        if key is None:
            return jobs
        # A coding agent's key reads its own environment and that environment's runs,
        # never a run it started: it read every call of those, so none of their cases
        # is held back from it.
        environment_id = key.simulation_environment_id
        # By id: a key lookup on a payload with no metadata is NULL, which an exclude
        # would drop too.
        started = HostedHarnessJob.no_workspace_objects.filter(
            environment_id=environment_id,
            payload__metadata__has_key="coding_agent_key_id",
        ).values("id")
        return jobs.filter(
            Q(id=environment_id) | Q(environment_id=environment_id)
        ).exclude(id__in=started)

    def _fix_run(self, request, pk, *, same_reader=False):
        """An Epoch of the caller's environments. ``same_reader``: for a coding agent
        that cannot read every case, only an attempt sent by its own kind of caller.
        Another caller's attempt holds back other cases, or none, so its verdict can
        name a case this one may not read."""
        try:
            run_id = UUID(str(pk))
        except (TypeError, ValueError):
            return None
        fix_runs = AgentFixRun.no_workspace_objects.filter(
            id=run_id, environment__in=self._jobs(request)
        )
        if same_reader and (reader := coding_agent_reader(request)) is not None:
            fix_runs = fix_runs.filter(request__outside_candidate__reader=reader)
        return fix_runs_for_read(fix_runs).select_related("environment").first()

    def _fix_run_for_verdict(self, request, pk):
        """Slim lookup for the verdict poll: enforces the same environment and reader
        scope as ``_fix_run(..., same_reader=True)`` without loading spend, check runs,
        or full Epoch annotations."""
        try:
            run_id = UUID(str(pk))
        except (TypeError, ValueError):
            return None
        fix_runs = AgentFixRun.no_workspace_objects.filter(
            id=run_id, environment__in=self._jobs(request)
        )
        if (reader := coding_agent_reader(request)) is not None:
            fix_runs = fix_runs.filter(request__outside_candidate__reader=reader)
        return fix_runs_for_verdict(fix_runs).first()

    def _hiding(self, request) -> dict:
        """How an Epoch read hides held-back cases for this caller. A person's session
        sees them. Any other caller reads each Epoch without its own held-back cases, and
        a coding agent also without every case its environment holds back from it
        (cases_readable), which every read it has hides."""
        context: dict[str, Any] = {"held_back_visible": is_browser_session(request)}
        if coding_agent_reader(request) is not None:
            readable: dict = {}
            ran: dict = {}

            def also_hidden(fix_run):
                if fix_run.environment_id not in readable:
                    readable[fix_run.environment_id] = (
                        cases_readable(request, fix_run.environment) or frozenset()
                    )
                run = fix_run.source_run
                if run is not None and run.id not in ran:
                    ran[run.id] = [one.key for one in scenario_results(run)]
                named = epoch_cases(
                    fix_run.request or {}, ran[run.id] if run is not None else []
                )
                return named - readable[fix_run.environment_id]

            context["also_hidden"] = also_hidden
        return context

    def _source_run(self, request, test_execution_id):
        """A user run of one of the caller's environments, by its test execution. An
        Epoch's own check run or a verify run is never one: an Epoch from it would see the
        cases its own fix held back."""
        return (
            self._jobs(request)
            .filter(
                user_runs(),
                test_execution_id=test_execution_id,
                environment__isnull=False,
            )
            .select_related("environment__environment_version", "environment_version")
            .first()
        )

    def _epoch(self, request, fix_run, serializer=AgentFixRunSerializer, **context):
        """An epoch's read. Only a person's signed-in session sees which cases were held
        back, so the Epoch page can mark them; a coding agent, the CLI or MCP never."""
        return serializer(
            fix_run,
            context={
                "user_id": str(request.user.id)
                if request.user.is_authenticated
                else None,
                **self._hiding(request),
                **preload_epoch_context([fix_run]),
                **context,
            },
        ).data

    @validated_request(
        query_serializer=AgentFixListQuerySerializer,
        responses={200: AgentFixRunListSerializer},
    )
    def list(self, request):
        """A user's epochs: an environment's, an agent's, or those of every
        environment in the workspace; newest first."""
        query = request.validated_query_data
        workspace_environments = listed_environments(request)
        environments = workspace_environments
        if "environment_id" in query:
            environments = environments.filter(id=query["environment_id"])
            if not environments.exists():
                return _not_found()
        agent_definition_id = query.get("agent_definition_id")
        fixes = collapse_verify_chains(
            listed_epochs(
                environments,
                states=query.get("state"),
                search=query.get("search"),
                agent_definition_id=agent_definition_id,
            )
        )
        paginator = _FixRunPages()
        page = paginator.paginate_queryset(fix_runs_for_list(fixes), request, view=self)
        page_items = list(page or [])
        response = paginator.get_paginated_response(
            AgentFixRunSerializer(
                page_items,
                many=True,
                context={
                    "user_id": (
                        str(request.user.id) if request.user.is_authenticated else None
                    ),
                    "issue_links": jobs_of_epochs(page_items),
                    **preload_epoch_context(page_items),
                    **self._hiding(request),
                },
            ).data
        )
        if epoch_agent_answers.from_agent(request):
            response.data = epoch_agent_answers.epoch_page(response.data)
            return response
        counts = epoch_counts(fixes, {fix.environment_id for fix in page_items})
        response.data["environment_counts"] = {
            str(env_id): n for env_id, n in counts.items()
        }
        response.data["environments"] = epoch_environments(
            workspace_environments,
            agent_definition_id=agent_definition_id,
        )
        return response

    @validated_request(
        query_serializer=AgentFixLaunchOptionsQuerySerializer,
        responses={200: AgentFixLaunchOptionsSerializer},
    )
    @action(detail=False, methods=["get"], url_path="launch-options")
    def launch_options(self, request):
        """What the launch form shows and prefills for a finished run, and what would
        refuse the launch now. Only a person's signed-in session reads the cases an Epoch
        on the run holds back, as for an Epoch's read; a coding agent, the CLI or MCP
        never."""
        source_run = self._source_run(
            request, request.validated_query_data["source_run_id"]
        )
        if source_run is None:
            return _not_found()
        options = launch_options(source_run)
        browser = is_browser_session(request)
        if not browser:
            hidden = run_held_back(source_run, options.scenarios)
            # A coding agent reads none of the cases its environment holds back.
            readable = cases_readable(request, source_run.environment)
            if readable is not None:
                hidden |= {one.key for one in options.scenarios} - readable
            options = hidden_launch_options(options, hidden)
        summary = (
            must_pass_summary(source_run, options.suggested.protected_scenario_keys)
            if browser
            else None
        )
        return Response(
            AgentFixLaunchOptionsSerializer(
                options, context={"must_pass_summary": summary}
            ).data
        )

    @validated_request(
        query_serializer=AgentFixVerifyOptionsQuerySerializer,
        responses={200: AgentFixVerifyOptionsSerializer},
    )
    @action(detail=False, methods=["get"], url_path="verify-options")
    def verify_options(self, request):
        """Selectable agent versions, finished baseline runs, and scenario split counts
        for verifying a change without a coding sandbox."""
        query = request.validated_query_data
        source_run = None
        if "source_run_id" in query:
            source_run = self._source_run(request, query["source_run_id"])
            if source_run is None or source_run.environment is None:
                return _not_found()
            environment = (
                self._jobs(request)
                .filter(id=source_run.environment_id, environment__isnull=True)
                .select_related(
                    "agent_version__agent_definition",
                    "run_test__agent_definition",
                    "environment_version",
                )
                .first()
            )
            if environment is None:
                return _not_found()
            if "environment_id" in query and environment.id != query["environment_id"]:
                return _not_found()
        else:
            environment = (
                self._jobs(request)
                .filter(id=query["environment_id"], environment__isnull=True)
                .select_related(
                    "agent_version__agent_definition",
                    "run_test__agent_definition",
                    "environment_version",
                )
                .first()
            )
            if environment is None:
                return _not_found()
        return Response(
            AgentFixVerifyOptionsSerializer(
                verify_options(
                    environment,
                    source_run=source_run,
                    held_back_visible=is_browser_session(request),
                )
            ).data
        )

    @validated_request(
        request_serializer=AgentFixVerifyCreateSerializer,
        responses={201: AgentFixRunSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="verify-change")
    def verify_change(self, request):
        """Verify a user-selected agent version (code or hosted) against a finished
        baseline run without spinning up a coding sandbox."""
        data = request.validated_data
        source_run = self._source_run(request, data["source_run_id"])
        if source_run is None:
            return _not_found()
        fix_run = start_verify_change(
            source_run,
            agent_version_id=data["agent_version_id"],
            summary=data["summary"],
            user=request.user,
            notify_me=data["notify_me"],
        )
        return Response(
            self._epoch(request, self._fix_run(request, fix_run.id)),
            status=status.HTTP_201_CREATED,
        )

    @validated_request(
        query_serializer=AgentFixCodingAgentBriefQuerySerializer,
        responses={200: AgentFixCodingAgentBriefSerializer},
    )
    @action(detail=False, methods=["get"], url_path="coding-agent-brief")
    def brief(self, request):
        """What a person's own coding agent reads to fix a finished run: its failing cases,
        never a held-back one, the agent's files, the rules, and how to submit."""
        source_run = self._source_run(
            request, request.validated_query_data["source_run_id"]
        )
        if source_run is None:
            return _not_found()
        mcp = epoch_agent_answers.from_agent(request)
        brief = AgentFixCodingAgentBriefSerializer(
            coding_agent_brief(source_run, reader=coding_agent_reader(request), mcp=mcp)
        ).data
        return Response(epoch_agent_answers.coding_agent_brief(brief) if mcp else brief)

    @validated_request(
        request_serializer=AgentFixCodingAgentAttemptSerializer,
        responses={201: AgentFixRunSerializer},
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="coding-agent-attempts",
        # Multipart only: the tree is a file, which a urlencoded form cannot carry.
        parser_classes=[MultiPartParser],
    )
    def submit_attempt(self, request):
        """Submit the tree a person's own coding agent made for a finished run. Future AGI
        checks it as a short Epoch: no model proposes a change, but each check runs the
        agent on the run's cases and uses credits. Read its verdict."""
        data = request.validated_data
        source_run = self._source_run(request, data["source_run_id"])
        if source_run is None:
            return _not_found()
        limit = settings.AGENT_FIX_MAX_UPLOAD_BYTES
        if data["tree"].size > limit:
            raise _tree_too_large(limit)
        return self._submitted(request, source_run, change=data["tree"].read())

    @validated_request(
        request_serializer=AgentFixCodingAgentChangesSerializer,
        responses={201: AgentFixRunSerializer},
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="coding-agent-attempts/changes",
        parser_classes=[JSONParser],
    )
    def submit_changes(self, request):
        """Submit a coding agent's fix for a finished run as its changes on the run's
        tree: each new or changed text file in full, and the paths it deletes. For a
        coding agent that can't upload a tree (MCP); it is checked as submit_attempt's."""
        data = request.validated_data
        source_run = self._source_run(request, data["source_run_id"])
        if source_run is None:
            return _not_found()
        return self._submitted(
            request,
            source_run,
            change=OutsideChanges(
                files={one["path"]: one["content"] for one in data["files"]},
                deleted=frozenset(data["deleted_paths"]),
            ),
        )

    def _submitted(self, request, source_run, *, change):
        """An outside attempt submitted, read as its caller reads an Epoch."""
        data = request.validated_data
        fix_run = submit_outside_attempt(
            source_run,
            change=change,
            summary=data["summary"],
            sent_base_commit=data["base_commit"],
            locked_paths=data.get("locked_paths"),
            budget_credits=data.get("budget_credits"),
            user=request.user,
            reader=coding_agent_reader(request),
        )
        return Response(
            self._epoch(
                request, self._fix_run(request, fix_run.id), held_back_visible=False
            ),
            status=status.HTTP_201_CREATED,
        )

    @validated_request(responses={200: AgentFixAttemptVerdictSerializer})
    @action(detail=True, methods=["get"])
    def verdict(self, request, pk=None):
        """An outside attempt's verdict: each tier's status, the static and target tiers'
        detail, and its must-pass regressions, none on a held-back case."""
        fix_run = self._fix_run_for_verdict(request, pk)
        if fix_run is None:
            return _not_found()
        return Response(AgentFixAttemptVerdictSerializer(attempt_verdict(fix_run)).data)

    @validated_request(
        request_serializer=AgentFixLaunchSerializer,
        responses={201: AgentFixRunSerializer},
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    def create(self, request):
        data = request.validated_data
        source_run = self._source_run(request, data["source_run_id"])
        if source_run is None:
            return _not_found()
        # A coding-agent reader can launch only against scenarios it may read.
        readable = cases_readable(request, source_run.environment)
        target_scenario_keys = data["target_scenario_keys"]
        if not is_browser_session(request) and readable is None:
            target_scenario_keys = _expand_non_browser_suggested_targets(
                source_run,
                target_scenario_keys,
                data["protected_scenario_keys"],
            )
        fix_run = launch_fix_run(
            source_run,
            target_scenario_keys=target_scenario_keys,
            protected_scenario_keys=data["protected_scenario_keys"],
            surfaces=data["surfaces"],
            locked_paths=data["locked_paths"],
            budget_usd=float(data["budget_credits"]),
            max_minutes=data.get("max_minutes"),
            user=request.user,
            allowed_models=data.get("allowed_models"),
            proposer_model=data.get("proposer_model"),
            reply_latency_margin_pct=data.get("reply_latency_margin_pct"),
            cost_margin_pct=data.get("cost_margin_pct"),
            cost_limit_usd=data.get("cost_limit_usd"),
            notify_user_ids=[str(request.user.id)] if data.get("notify_me") else (),
            readable=readable,
        )
        return Response(
            self._epoch(request, self._fix_run(request, fix_run.id)),
            status=status.HTTP_201_CREATED,
        )

    @validated_request(responses={200: AgentFixRunDetailSerializer})
    def retrieve(self, request, pk=None):
        fix_run = self._fix_run(request, pk)
        if fix_run is None:
            return _not_found()
        return Response(self._epoch(request, fix_run, AgentFixRunDetailSerializer))

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={201: AgentFixRunSerializer},
    )
    @action(detail=True, methods=["post"])
    def retry(self, request, pk=None):
        """Start a failed fix again: a new fix with the same request. The check runs the
        failed one finished are reused, so the user does not pay for them twice."""
        fix_run = self._fix_run(request, pk)
        if fix_run is None:
            return _not_found()
        retried = retry_fix_run(fix_run, user=request.user)
        return Response(
            self._epoch(request, self._fix_run(request, retried.id)),
            status=status.HTTP_201_CREATED,
        )

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: AgentFixRunSerializer},
    )
    @action(detail=True, methods=["post"])
    def stop(self, request, pk=None):
        fix_run = self._fix_run(request, pk)
        if fix_run is None:
            return _not_found()
        request_stop(fix_run)
        return Response(self._epoch(request, self._fix_run(request, pk)))

    @validated_request(
        request_serializer=AgentFixNotifySerializer,
        responses={200: AgentFixNotifyResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def notify(self, request, pk=None):
        """Subscribe, unsubscribe, or toggle the completion email for the current user."""
        fix_run = self._fix_run(request, pk)
        if fix_run is None:
            return _not_found()
        notify_me = toggle_notify_fix_run(
            fix_run,
            user=request.user,
            enabled=request.validated_data.get("enabled"),
        )
        return Response({"notify_me": notify_me})

    @validated_request(
        request_serializer=AgentFixContinueSerializer,
        responses={201: AgentFixRunSerializer},
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    @action(detail=True, methods=["post"], url_path="continue")
    def continue_run(self, request, pk=None):
        """Resume a paused Epoch in place with added credits or time."""
        fix_run = self._fix_run(request, pk)
        if fix_run is None:
            return _not_found()
        data = request.validated_data
        continued = continue_fix_run(
            fix_run,
            budget_credits=data.get("budget_credits"),
            extra_minutes=data.get("extra_minutes"),
            user=request.user,
            notify_me=bool(data.get("notify_me")),
        )
        return Response(
            self._epoch(request, self._fix_run(request, continued.id)),
            status=status.HTTP_201_CREATED,
        )

    @validated_request(
        request_serializer=AgentFixRecheckRequestSerializer,
        responses={201: AgentFixRunSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def recheck(self, request, pk=None):
        """Re-check a stale winner's patch on the environment's current agent version."""
        fix_run = self._fix_run(request, pk)
        if fix_run is None:
            return _not_found()
        rechecked = start_recheck_fix_run(
            fix_run,
            user=request.user,
            notify_me=bool(request.validated_data.get("notify_me")),
        )
        return Response(
            self._epoch(request, self._fix_run(request, rechecked.id)),
            status=status.HTTP_201_CREATED,
        )

    @validated_request(
        request_serializer=AgentFixDispositionSerializer,
        responses={200: AgentFixRunSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def disposition(self, request, pk=None):
        """Mark a finished unshipped Epoch superseded or dismissed, or reopen it."""
        fix_run = self._fix_run(request, pk)
        if fix_run is None:
            return _not_found()
        set_fix_run_disposition(
            fix_run,
            closed_as=request.validated_data["closed_as"],
            user=request.user,
        )
        return Response(self._epoch(request, self._fix_run(request, pk)))

    def _candidate(self, request, pk, candidate_id):
        fix_run = self._fix_run(request, pk)
        if fix_run is None:
            return None
        try:
            candidate_uuid = UUID(str(candidate_id))
        except (TypeError, ValueError):
            return None
        chain_ids = (
            [run.id for run in verify_chain(fix_run)]
            if is_verify_mode(fix_run)
            else [fix_run.id]
        )
        return (
            AgentFixCandidate.no_workspace_objects.filter(
                fix_run_id__in=chain_ids, id=candidate_uuid
            )
            .select_related(
                "fix_run__environment", "fix_run__base_agent_version", "agent_version"
            )
            .first()
        )

    @staticmethod
    def _override_reason(request) -> str:
        """The reason to ship a candidate its checks refused. Only a person decides that,
        in Future AGI: an API key, the CLI or MCP is refused."""
        reason: str = request.validated_data["override_reason"]
        if reason and not is_browser_session(request):
            raise _needs_person()
        return reason

    @validated_request(
        request_serializer=AgentFixShipSerializer,
        responses={200: AgentFixMakeDefaultSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"candidates/(?P<candidate_id>[0-9a-f-]{36})/make-default",
    )
    def make_default(self, request, pk=None, candidate_id=None):
        reason = self._override_reason(request)
        candidate = self._candidate(request, pk, candidate_id)
        if candidate is None:
            return _not_found()
        with _asks_no_agent_for_a_reason(request):
            outcome = make_candidate_default(
                candidate, user=request.user, override_reason=reason
            )
        return Response({"outcome": outcome})

    @validated_request(
        request_serializer=AgentFixShipSerializer,
        responses={200: AgentFixPullRequestSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"candidates/(?P<candidate_id>[0-9a-f-]{36})/pull-request",
    )
    def pull_request(self, request, pk=None, candidate_id=None):
        """A GitHub agent's winner, or a candidate only its must-pass check refused with
        the user's reason, opened once as a pull request on its repository."""
        reason = self._override_reason(request)
        candidate = self._candidate(request, pk, candidate_id)
        if candidate is None:
            return _not_found()
        with _asks_no_agent_for_a_reason(request):
            url = open_pull_request(
                candidate, user=request.user, override_reason=reason
            )
        return Response({"pull_request_url": url})

    @swagger_auto_schema(
        responses={
            200: openapi.Response(
                description="The candidate's change as a git patch.",
                schema=openapi.Schema(type=openapi.TYPE_STRING),
            )
        }
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"candidates/(?P<candidate_id>[0-9a-f-]{36})/patch",
    )
    # Not named `patch`: a viewset method by that name answers HTTP PATCH on every route.
    def candidate_patch(self, request, pk=None, candidate_id=None):
        """The candidate's change as a git patch on the base version, to apply by hand."""
        candidate = self._candidate(request, pk, candidate_id)
        if candidate is None:
            return _not_found()
        body = agent_fix_engine.verified_candidate_patch(candidate)
        if epoch_agent_answers.from_agent(
            request
        ) and not epoch_agent_answers.fits_an_answer(body):
            # Cut to fit, a patch would not apply.
            files = stored_files(candidate)
            raise HostedHarnessError(
                "fix_patch_too_large",
                f"This patch is {len(body) // 1024} KB, more than an MCP answer holds."
                f"{f' {changes_line(files)}' if files else ''} Open the Epoch in Future"
                " AGI to download it.",
                status_code=413,
            )
        response = HttpResponse(body, content_type="text/x-diff")
        response["Content-Disposition"] = (
            f'attachment; filename="fix-{candidate.fix_run_id}-attempt-{candidate.attempt}.patch"'
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response

    @validated_request(
        query_serializer=SandboxLogQuerySerializer,
        responses={
            200: SandboxLogResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: ApiErrorResponseSerializer,
            404: ApiErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["get"], url_path="logs")
    def logs(self, request, pk=None):
        """Normalized sandbox logs for one Epoch run."""
        refused = refuse_coding_agent_logs(request)
        if refused is not None:
            return refused
        try:
            run_id = UUID(str(pk))
        except (TypeError, ValueError):
            return _not_found()
        fix_run = self._fix_run(request, run_id)
        if fix_run is None:
            return _not_found()
        filters, download = filters_from_request(request)
        payload = build_epoch_sandbox_logs(fix_run, filters=filters)
        return sandbox_log_response(
            request,
            payload,
            download=download,
            filename_stem=f"epoch-{fix_run.id}",
        )


class AgentFixEngineViewSet(viewsets.ViewSet):
    """The calls the improvement engine makes from its sandbox, for its one fix run.

    Fields these routes do not know are ignored, not refused: the engine template and the
    platform ship apart, and a newer template must still be heard by an older platform."""

    authentication_classes = [AgentFixEngineAuthentication]
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        return _engine_error_response(exc) or super().handle_exception(exc)

    @property
    def _fix_run(self) -> AgentFixRun:
        return self.request.auth

    @action(detail=True, methods=["get"])
    def brief(self, request, pk=None):
        return Response(engine_brief(self._fix_run).model_dump(mode="json"))

    @swagger_auto_schema(
        produces=["application/gzip"],
        responses={
            200: openapi.Response(
                description="Gzipped tar archive of the fix run's base source tree.",
                schema=openapi.Schema(type=openapi.TYPE_FILE),
            )
        },
    )
    @action(detail=True, methods=["get"])
    def source(self, request, pk=None):
        body = agent_fix_engine.source_archive(self._fix_run)
        return HttpResponse(body, content_type="application/gzip")

    @swagger_auto_schema(
        produces=["application/gzip"],
        responses={
            200: openapi.Response(
                description="Gzipped tar archive of the submitted candidate tree.",
                schema=openapi.Schema(type=openapi.TYPE_FILE),
            ),
            404: ApiErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["get"])
    def submitted(self, request, pk=None):
        """The tree an outside attempt verifies, `source/`-rooted like ``source``."""
        body = agent_fix_engine.submitted_archive(self._fix_run)
        if body is None:
            return _not_found()
        return HttpResponse(body, content_type="application/gzip")

    @validated_request(
        request_serializer=AgentFixCandidateUploadSerializer,
        responses={201: AgentFixCandidateCreatedSerializer},
    )
    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    def candidates(self, request, pk=None):
        data = request.validated_data
        candidate, status_ = agent_fix_engine.add_candidate(
            self._fix_run,
            attempt=data["attempt"],
            summary=data["summary"],
            tree=data["tree"].read(),
        )
        created = CandidateCreated(
            candidate_id=str(candidate.id),
            agent_version_id=str(candidate.agent_version_id),
            preflight_status=status_,
        )
        return Response(created.model_dump(mode="json"), status=status.HTTP_201_CREATED)

    @validated_request(
        request_serializer=AgentFixCheckRunRequestSerializer,
        responses={202: AgentFixCheckRunCreatedSerializer},
    )
    @action(detail=True, methods=["post"], url_path="check-runs")
    def check_runs(self, request, pk=None):
        run = agent_fix_engine.start_check_run(
            self._fix_run, CheckRunRequest.model_validate(request.validated_data)
        )
        return Response({"run_id": str(run.id)}, status=status.HTTP_202_ACCEPTED)

    @action(
        detail=True,
        methods=["get"],
        url_path=r"check-runs/(?P<run_id>[0-9a-f-]{36})",
    )
    def check_run(self, request, pk=None, run_id=None):
        try:
            check_run_id = UUID(str(run_id))
        except (TypeError, ValueError):
            return _not_found()
        # A retry reads the check runs the fixes it retries finished, as its own.
        run = (
            HostedHarnessJob.no_workspace_objects.filter(
                id=check_run_id, fix_run_id__in=fix_lineage(self._fix_run)
            )
            .select_related("fix_run")
            .first()
        )
        if run is None:
            return _not_found()
        return Response(check_run_status(run, self._fix_run).model_dump(mode="json"))

    @validated_request(
        request_serializer=AgentFixCheckRunCancelRequestSerializer,
        responses={200: AgentFixCheckRunCancelResponseSerializer},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"check-runs/(?P<run_id>[0-9a-f-]{36})/cancel",
    )
    def cancel_check_run(self, request, pk=None, run_id=None):
        run = agent_fix_engine.cancel_check_run(
            self._fix_run,
            run_id,
            reason=request.validated_data.get("reason") or "",
        )
        return Response(
            AgentFixCheckRunCancelResponseSerializer(
                {"run_id": run.id, "state": run.state}
            ).data
        )

    @validated_request(
        request_serializer=AgentFixEngineReportSerializer,
        responses={200: AgentFixEngineStateSerializer},
    )
    @action(detail=True, methods=["post"])
    def report(self, request, pk=None):
        fix_run = agent_fix_engine.apply_report(
            self._fix_run, EngineReport.model_validate(request.validated_data)
        )
        return Response({"state": fix_run.state})


class _GatewayReply(BaseContentNegotiation):
    """A model reply is the gateway's bytes as sent, so the client's Accept header is not
    negotiated: a client that asks for a stream gets the service's refusal, not a 406."""

    def select_parser(self, request, parsers):
        return parsers[0]

    def select_renderer(self, request, renderers, format_suffix=None):
        return renderers[0], renderers[0].media_type


class AgentFixModelView(AsyncAPIView):
    """The engine's model calls, at the path an OpenAI-compatible client builds from its
    base URL: no trailing slash, so it is routed on its own, not by the router."""

    authentication_classes = [AgentFixEngineAuthentication]
    permission_classes = [IsAuthenticated]
    content_negotiation_class = _GatewayReply

    def handle_exception(self, exc):
        return _engine_error_response(exc) or super().handle_exception(exc)

    @swagger_auto_schema(
        # An OpenAI chat completion request, forwarded as sent: checked in the service.
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT, additional_properties=True
        ),
        runtime_request_validation=True,
        responses={200: "the gateway's reply, as it sent it"},
    )
    async def post(self, request, pk=None):
        reply = await agent_fix_models.async_complete(request.auth, request.body)
        return HttpResponse(
            reply.body, status=reply.status_code, content_type=reply.content_type
        )
