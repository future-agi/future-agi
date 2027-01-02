from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.core.paginator import Paginator
from django.utils import timezone
from django.utils.functional import cached_property
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from agentcc.permissions import RefusesSupportWritesMixin
from model_hub.models.develop_dataset import Dataset
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    EvidenceImport,
    HostedHarnessJob,
    TestExecution,
)
from simulate.pydantic_schemas.agent_fix_issue import IssueLaunch
from simulate.selectors.agent_environments import (
    environment_jobs,
    listed_environment_scope,
    listed_under_any,
    still_listed_ids,
)
from simulate.selectors.agent_fix_issue import import_open_job, issue_scenarios
from simulate.selectors.agent_fix_outside import (
    import_readable,
    previewed_readable,
    read_then_mark,
    resolve_import_readable,
)
from simulate.selectors.error_feed_evidence import (
    agent_observe_project,
    error_feed_issues,
    imported_dataset_rows,
    imported_observe_sources,
    issue_situations,
)
from simulate.selectors.evidence_import import (
    MAX_IMPORTED_IDS,
    SessionTraces,
    environment_evidence_import,
    evidence_dataset,
    evidence_project,
    import_bundle,
    open_evidence_imports,
    readable_import_cases,
    scenario_provenance,
)
from simulate.selectors.evidence_review import (
    case_detail,
    import_review,
    is_agent_project,
    linked_agent_ids,
    peek,
    review_import,
)
from simulate.selectors.failing_case_evidence import failing_cases_picker
from simulate.selectors.held_back import (
    coding_agent_key,
    coding_agent_reader,
    detail_without,
    members_without,
    refusal_body,
    refuse_coding_agent_split,
    verify_result,
    verify_run,
)
from simulate.selectors.runs import (
    comparable_executions,
    user_environment_runs,
    user_executions,
)
from simulate.serializers.compare_runs import (
    HarnessCompareRunsQuerySerializer,
    HarnessCompareRunsSerializer,
)
from simulate.serializers.evidence_import import (
    ErrorFeedIssuesQuerySerializer,
    ErrorFeedIssuesResponseSerializer,
    ErrorFeedSituationsQuerySerializer,
    ErrorFeedSituationsResponseSerializer,
    EvidenceCaseIdsSerializer,
    EvidenceImportAddResponseSerializer,
    EvidenceImportAddSerializer,
    EvidenceImportCaseDetailSerializer,
    EvidenceImportCreateSerializer,
    EvidenceImportDraftSerializer,
    EvidenceImportListItemSerializer,
    EvidenceImportMergeSerializer,
    EvidenceImportRefusalSerializer,
    EvidenceImportRejectSerializer,
    EvidenceImportReviewSerializer,
    EvidenceImportRunEpochSerializer,
    EvidenceImportSerializer,
    EvidencePeekQuerySerializer,
    EvidencePeekSerializer,
    FailingCasesQuerySerializer,
    FailingCasesResponseSerializer,
    ImportedSourcesQuerySerializer,
    ImportedSourcesResponseSerializer,
)
from simulate.serializers.harness_actors import (
    HarnessActorChangesSerializer,
    HarnessActorDeleteQuerySerializer,
    HarnessActorLimitsSerializer,
    HarnessActorLimitsWriteSerializer,
    HarnessActorListSerializer,
    HarnessActorUnresolvedAcceptSerializer,
    HarnessActorValidateSerializer,
    HarnessActorValidationSerializer,
    HarnessActorViewQuerySerializer,
    HarnessActorViewSerializer,
    HarnessActorWriteSerializer,
    HarnessActorWrittenSerializer,
    HarnessEnvironmentFileRoleSerializer,
    HarnessEnvironmentFileUploadedSerializer,
    HarnessEnvironmentFileUploadSerializer,
    editor_problems,
)
from simulate.serializers.harness_design_review import (
    DesignApproveRequestSerializer,
    DesignEditRequestSerializer,
    DesignImpactQuerySerializer,
    DesignImpactSerializer,
    DesignReviewSerializer,
    DesignSourceRemoveRequestSerializer,
    DesignSourcesSerializer,
    ScratchDesignApproveRequestSerializer,
    ScratchDesignEditRequestSerializer,
    ScratchDesignEditsSerializer,
    ScratchDesignImpactQuerySerializer,
    ScratchDesignImpactSerializer,
)
from simulate.serializers.harness_environment import (
    HarnessAgentCredentialsResponseSerializer,
    HarnessAgentPolicyResponseSerializer,
    HarnessAgentPolicySerializer,
    HarnessAgentVersionCreateSerializer,
    HarnessCapabilityCasePageSerializer,
    HarnessCapabilityCasesQuerySerializer,
    HarnessCapabilityHistoryQuerySerializer,
    HarnessCapabilityRecheckResponseSerializer,
    HarnessCapabilityRecheckSerializer,
    HarnessCapabilitySelectionQuerySerializer,
    HarnessCapabilitySelectionReportSerializer,
    HarnessCapabilitySelectionSerializer,
    HarnessCertifiedPairingPageSerializer,
    HarnessChooseSplitSerializer,
    HarnessDefaultMoveSerializer,
    HarnessDefaultMoveValidatingSerializer,
    HarnessDraftReviewSerializer,
    HarnessDraftSaveResponseSerializer,
    HarnessDraftSaveSerializer,
    HarnessDraftsSerializer,
    HarnessDraftValidateResponseSerializer,
    HarnessDraftValidateSerializer,
    HarnessEnvironmentAddEvaluationSerializer,
    HarnessEnvironmentAvailableEvalsSerializer,
    HarnessEnvironmentBuildResumeRequestSerializer,
    HarnessEnvironmentBuildResumeResponseSerializer,
    HarnessEnvironmentBuildRetryRequestSerializer,
    HarnessEnvironmentBuildRetrySerializer,
    HarnessEnvironmentDetailQuerySerializer,
    HarnessEnvironmentDetailSerializer,
    HarnessEnvironmentDetailV2Serializer,
    HarnessEnvironmentEvalEditSerializer,
    HarnessEnvironmentEvalRequirementSerializer,
    HarnessEnvironmentListQuerySerializer,
    HarnessEnvironmentListResponseSerializer,
    HarnessEnvironmentObservabilityRequestSerializer,
    HarnessEnvironmentRenameSerializer,
    HarnessEnvironmentRunEvaluationQueuedSerializer,
    HarnessEnvironmentRunEvaluationsQueuedSerializer,
    HarnessEnvironmentRunEvaluationsSerializer,
    HarnessEnvironmentSurfaceSitesResponseSerializer,
    HarnessEnvironmentSurfaceSitesSerializer,
    HarnessEnvironmentToolCallEvaluationSerializer,
    HarnessHistoryQuerySerializer,
    HarnessHistoryResponseSerializer,
    HarnessLockPreviewSerializer,
    HarnessLockRefusalSerializer,
    HarnessLockVersionSerializer,
    HarnessNudgeAnswerSerializer,
    HarnessNudgeListQuerySerializer,
    HarnessNudgeSerializer,
    HarnessReadinessFixResponseSerializer,
    HarnessReadinessFixStartSerializer,
    HarnessReviewDecisionsSerializer,
    HarnessRunPlanQuerySerializer,
    HarnessRunPlanSerializer,
    HarnessScenarioArchiveSerializer,
    HarnessScenarioBulkArchiveResponseSerializer,
    HarnessScenarioBulkArchiveSerializer,
    HarnessScenarioLifecycleResponseSerializer,
    HarnessScenarioRecordsQuerySerializer,
    HarnessScenarioRecordsResponseSerializer,
    HarnessScenarioRestoreSerializer,
    HarnessScenarioRevisionsSerializer,
    HarnessScenarioRunningValidationSerializer,
    HarnessScenarioRunsQuerySerializer,
    HarnessScenarioRunsResponseSerializer,
    HarnessScenarioValidateResponseSerializer,
    HarnessScenarioValidateSerializer,
    HarnessScenarioValidationQuerySerializer,
    HarnessScenarioValidationStatusSerializer,
    HarnessSecretCompareResponseSerializer,
    HarnessSecretCompareSerializer,
    HarnessSourceAcceptPendingSerializer,
    HarnessSourceAcceptResponseSerializer,
    HarnessSourceAcceptSerializer,
    HarnessSourceCapabilitiesSerializer,
    HarnessSourceChangesSerializer,
    HarnessSourceFileListInspector,
    HarnessSourcePrepareResponseSerializer,
    HarnessSourcePrepareSerializer,
    HarnessSourceSummarySerializer,
    HarnessSourceUploadPrepareSerializer,
    HarnessSplitBoardSerializer,
    HarnessSuiteMemberPageSerializer,
    HarnessSuiteMemberSerializer,
    HarnessSuiteMembersQuerySerializer,
    HarnessUnlockForbiddenSerializer,
    HarnessUnlockVersionSerializer,
    HarnessUpstreamSourceAcceptPendingSerializer,
    HarnessUpstreamSourceAcceptSerializer,
    HarnessUpstreamSourceChangesSerializer,
    HarnessVerifyCreateResponseSerializer,
    HarnessVerifyCreateSerializer,
    HarnessVerifyResultSerializer,
    HarnessVersionDiffQuerySerializer,
    HarnessVersionDiffSerializer,
    HarnessVersionsSerializer,
)
from simulate.serializers.harness_hand_edits import (
    HarnessHandEditRefusalSerializer,
    HarnessHandEditRequestSerializer,
    HarnessHandEditUndoSerializer,
)
from simulate.serializers.harness_job import (
    HARNESS_OPERATION_KEY,
    HarnessRunCreateSerializer,
    RunLimitRefusalSerializer,
)
from simulate.serializers.harness_run_report import (
    HarnessRunReportQuerySerializer,
    HarnessRunReportSerializer,
)
from simulate.serializers.live_view import (
    HarnessRunSubmitResponseSerializer,
    RunByIdempotencyKeyQuerySerializer,
    RunByIdempotencyKeyResponseSerializer,
    RunNotCreatedErrorSerializer,
)
from simulate.serializers.response.agent_definition import (
    AgentDefinitionEditResponseSerializer,
    AgentDefinitionResponseSerializer,
    ProductionProjectConflictResponseSerializer,
)
from simulate.serializers.response.run_test import SimulateEvalConfigResponseSerializer
from simulate.serializers.sandbox_logs import (
    SandboxLogQuerySerializer,
    SandboxLogResponseSerializer,
)
from simulate.services import (
    harness_actor_reads,
    harness_actor_uploads,
    harness_actor_validation,
    harness_actor_view,
    harness_actors,
    harness_file_roles,
    harness_hand_edits,
)
from simulate.services.agent_answers import (
    compact_environment,
    compact_environment_row,
)
from simulate.services.agent_fix_issue import import_epoch_blocker, run_import_epoch
from simulate.services.agent_run_answers import compact_comparison
from simulate.services.agent_version_answers import (
    compact_readiness,
    compact_review,
    compact_versions,
)
from simulate.services.evidence_drafts import start_drafting, stop_batches
from simulate.services.evidence_import import (
    ErrorFeedPick,
    ImportSettings,
    TranscriptInput,
    add_to_suite,
    cases_not_failing,
    create_dataset_import,
    create_error_feed_import,
    create_evidence_import,
    create_failing_case_import,
    create_transcript_import,
    discard_evidence_import,
    merge_cases,
    reject_cases,
    selected_sources,
    unreject_cases,
)
from simulate.services.harness_actor_rules import UPLOAD_MAX_BYTES, ActorLimits
from simulate.services.harness_actor_validation import Problem
from simulate.services.harness_environment import (
    EnvironmentStatusPredicates,
    annotate_for_list,
    environment_detail,
    environment_rows,
    eval_modality,
    filter_for_list,
    listed_status_counts,
    with_version_contract,
)
from simulate.services.harness_provider import (
    _usage_limit_response,
    get_harness_provider,
    listed_environments,
    request_organization,
    request_workspace,
    scope_jobs,
)
from simulate.services.harness_verify import (
    preview_required_held_back,
    require_default_suite,
    start_verify,
)
from simulate.services.harness_versioning import read as version_reads
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    effective_max_executions_per_run,
)
from simulate.services.live_view_flag import live_view_enabled
from simulate.services.run_limit_unit import (
    CallersCreditUnitMixin,
    credit_unit_context,
)
from simulate.services.sandbox_logs import build_job_sandbox_logs
from simulate.throttles import HarnessSecretCompareThrottle
from simulate.views import epoch_agent_answers
from simulate.views.harness_starting_records import HarnessStartingRecordsMixin
from simulate.views.sandbox_logs import (
    filters_from_request,
    refuse_coding_agent_logs,
    sandbox_log_response,
)
from tfc.ee_gating import EEFeature, check_ee_feature
from tfc.routers import primary_required
from tfc.utils.api_contracts import ManagementAPIAutoSchema, validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiErrorResponseSerializer,
    ApiErrorWithDetailsResponseSerializer,
    ApiTextErrorResponseSerializer,
    EmptyRequestSerializer,
    ViewerReadOnlyErrorSerializer,
)
from tfc.utils.errors import format_validation_error
from tfc.utils.pagination import ExtendedPageNumberPagination
from tracer.utils.workspace_scope import (
    project_queryset_for_request,
    project_workspace_scope_q,
)

if TYPE_CHECKING:
    from simulate.services.harness_readiness import Pairing


def _refused(code: str, errors: dict) -> Response:
    """A request its serializer refuses, answered as the service refuses one: `code` (400)."""
    refused = HostedHarnessError(code, format_validation_error(errors))
    return Response(refused.as_dict(), status=status.HTTP_400_BAD_REQUEST)


def _limits_refused(errors: dict) -> Response:
    """Limits their serializer refuses, as the service refuses them: `limits_invalid` with a problem per limit."""
    limits = errors.get("limits")
    if set(errors) != {"limits"} or not isinstance(limits, dict):
        return _refused("limits_invalid", errors)
    refused = harness_actor_validation.limits_invalid(
        editor_problems(HarnessActorLimitsSerializer(), limits)
    )
    return Response(refused.as_dict(), status=status.HTTP_400_BAD_REQUEST)


# A read of the dataset rows an environment already holds, refused: the same
# whichever of the two was not found, so it never says which one exists.
IMPORTED_ROWS_NOT_FOUND = "Environment or dataset not found"


def _changes_problems(errors: dict) -> list[Problem] | None:
    """The problems of an actor's `changes` and `id` their serializer refuses, on the editor's fields; none when the
    request is wrong elsewhere too."""
    changes = errors.get("changes", {})
    if not set(errors) <= {"changes", "id"} or not isinstance(changes, dict):
        return None
    return editor_problems(HarnessActorChangesSerializer(), changes) + editor_problems(
        HarnessActorValidateSerializer(),
        {key: value for key, value in errors.items() if key == "id"},
    )


def _actor_write_refused(errors: dict) -> Response:
    """An actor write whose `changes` its serializer refuses, answered as the check refuses one: `actor_invalid`
    (400) with its problems."""
    problems = _changes_problems(errors)
    if problems is None:
        return Response(
            build_error_envelope(errors), status=status.HTTP_400_BAD_REQUEST
        )
    refused = harness_actor_validation.actor_invalid(problems)
    return Response(refused.as_dict(), status=status.HTTP_400_BAD_REQUEST)


def _actor_check_refused(errors: dict) -> Response:
    """An actor check whose `changes` its serializer refuses: a verdict (200) with its problems, as for any other
    problem with the edit."""
    problems = _changes_problems(errors)
    if problems is None:
        return Response(
            build_error_envelope(errors), status=status.HTTP_400_BAD_REQUEST
        )
    return Response(harness_actors.request_problems_verdict(problems))


def _hand_edit_refused(errors: dict) -> Response:
    return _refused("validation_error", errors)


# What a hand edit of the contract, or its undo, may answer besides the drafts.
_HAND_EDIT_RESPONSES = {
    400: ApiErrorWithDetailsResponseSerializer,
    403: ViewerReadOnlyErrorSerializer,
    404: ApiErrorWithDetailsResponseSerializer,
    409: ApiErrorWithDetailsResponseSerializer,
    422: HarnessHandEditRefusalSerializer,
}


def _upload_refused(errors: dict) -> Response:
    return _refused(
        "upload_kind_unknown" if "kind" in errors else "upload_invalid", errors
    )


def _touch_content(job):
    """Record that the environment's content changed, for the list's clock.

    Which evals grade an environment is part of what the environment is, so
    binding or removing one moves the row the same way a pipeline stage does,
    and so is whether its tool calls are graded.
    """
    job.content_updated_at = timezone.now()
    job.save(update_fields=["content_updated_at", "updated_at"])


def _bound_by_name(run_test, name):
    """The live config this environment already binds under ``name``, if any.

    "Grade this run" names an eval the environment already has. A person may
    have added it from outside the harness's offer or under a name of their
    own, so the offer's gates would refuse it even though it is bound and
    gradeable. A config's own name wins over any template's name, so a
    config cannot be shadowed by an older one whose template happens to be
    called the same; within each, the oldest binding wins.
    """
    from simulate.services.harness_evals import selected_eval_configs

    configs = selected_eval_configs(run_test)
    for config in configs:
        if name == str(config.name or ""):
            return config
    for config in configs:
        if name == str(getattr(config.eval_template, "name", "") or ""):
            return config
    return None


def _selected_keys(
    pairing: "Pairing", *, keys: list[str] | None, exclude: list[str] | None
) -> list[str] | None:
    """The keys a readiness read selects: ``keys``, or the pairing's suite without ``exclude``."""
    from simulate.services.harness_scenario_needs import case_needs
    from simulate.services.hosted_harness import exclude_from_suite

    # TODO: a suite version with no member rows reads in document order here, while
    # all_run_keys (the run and plan) finds no scenarios for it.
    return exclude_from_suite(
        exclude,
        include=keys,
        suite=lambda: [
            one.key
            for one in case_needs(
                environment_version=pairing.environment_version,
                suite_version=pairing.suite_version,
            )
        ],
    )


def _selection_report(request, job, picks, *, keys, exclude, trials):
    from simulate.services.harness_failure_attribution import viewer_audience
    from simulate.services.harness_readiness import resolve_pairing, selection_report

    pairing = resolve_pairing(job, **picks)
    keys = _selected_keys(pairing, keys=keys, exclude=exclude)
    report = selection_report(
        pairing, keys=keys, trials=trials, audience=viewer_audience(request)
    )
    if getattr(request, "mcp_response", False):
        return compact_readiness(report)
    return report


def _all_versions(request, job) -> dict:
    """Every version of an environment as its caller reads it: an agent's in short."""
    versions = version_reads.list_versions(job)
    if getattr(request, "mcp_response", False):
        return compact_versions(versions)
    return dict(versions)


def _saved(request, saved, not_active) -> dict:
    """What a save of the drafts answers; an agent reads its versions in short."""
    answer = {**saved, "not_active": not_active}
    if getattr(request, "mcp_response", False):
        answer["versions"] = compact_versions(saved["versions"])
    return answer


def _held_back_from(request, job, suite_version_id=None) -> tuple[str, ...]:
    """The scenarios this caller may not read: the held-back cases for a coding agent,
    chosen on its first read; none for anyone else. A coding agent may read or pick
    only the default suite: ``suite_version_id`` is refused as not found otherwise."""
    if coding_agent_key(request) is None:
        return ()
    return require_default_suite(job, suite_version_id).scenario_keys


def _with_issues(job, members: list[dict]) -> list[dict]:
    """Each suite member with the Error Feed issue and evidence origin it came from, if any."""
    member_keys = [member["scenario_key"] for member in members]
    issues = issue_scenarios(job, member_keys)
    origins = scenario_provenance(job, member_keys)
    return [
        {
            **member,
            "issue_cluster_id": issue.cluster_id if issue else None,
            "issue_project_id": issue.project_id if issue else None,
            "evidence_origin": origins.get(member["scenario_key"]),
        }
        for member in members
        for issue in [issues.get(member["scenario_key"])]
    ]


def _uuid_or_none(value):
    """The id as a UUID, or ``None`` when it is not one.

    The router matches any segment without a slash or dot, so a hand-edited URL
    reaches the view as a string the column cannot hold. Filtering on it raises
    a Django ``ValidationError``, which DRF's handler does not translate and
    which therefore surfaces as a 500. A miss is the honest answer: the caller
    named something that cannot exist.
    """
    try:
        return UUID(str(value))
    except (AttributeError, TypeError, ValueError):
        return None


def _bundle(request, job, evidence_import, evidence=None, *, traces=None):
    """An import as its caller reads it: a coding agent's read leaves out the cases its
    environment holds back from it, and keeps the ones it reads shown (import_readable).
    ``traces``: what Observe said earlier in the request (_asked)."""
    if traces is None:
        traces = SessionTraces(job.id)
    return import_bundle(
        evidence_import,
        evidence,
        readable=import_readable(request, job, evidence_import, traces=traces),
        traces=traces,
        redacted=epoch_agent_answers.from_agent(request),
    )


def _shown_import(request, bundle) -> dict:
    """An import's bundle as its caller reads it: an agent's in short."""
    data = EvidenceImportSerializer(bundle).data
    if epoch_agent_answers.from_agent(request):
        return epoch_agent_answers.evidence_import(data)
    return data


def _asked(request, job, evidence_import) -> SessionTraces:
    """Observe asked now, before a call stores anything, what the read answering it
    asks (resolve_import_readable): a call refused because Observe cannot say which
    session a trace is in stores nothing. Pass it to that read."""
    traces = SessionTraces(job.id)
    resolve_import_readable(request, job, evidence_import, traces)
    return traces


def _editable_import(job, identifier):
    """An import this page may draft, add or discard. An Error Feed issue's import
    belongs to its epoch, whose page finishes it."""
    evidence_import = environment_evidence_import(job, identifier)
    if evidence_import is None:
        raise NotFound("Evidence import not found")
    if evidence_import.source_issue_id is not None:
        raise HostedHarnessError(
            "evidence_import_of_issue",
            "This import belongs to an epoch from an Error Feed issue. Review it on"
            " that epoch's page.",
            status_code=409,
        )
    if import_open_job(evidence_import) is not None:
        raise HostedHarnessError(
            "evidence_import_in_epoch",
            "Run Epoch already started from this import.",
            status_code=409,
        )
    return evidence_import


class HarnessEnvironmentDetailAutoSchema(ManagementAPIAutoSchema):
    def get_response_serializers(self):
        return {
            **super().get_response_serializers(),
            200: HarnessEnvironmentDetailSerializer,
        }

    def get_responses(self):
        responses = super().get_responses()
        responses["200"]["x-contract-version-2"] = self.serializer_to_schema(
            HarnessEnvironmentDetailV2Serializer()
        )
        return responses


def _counted_paginator(count: int) -> type[Paginator]:
    class CountedPaginator(Paginator):
        @cached_property
        def count(self) -> int:
            return count

    return CountedPaginator


class HarnessEnvironmentViewSet(
    RefusesSupportWritesMixin,
    CallersCreditUnitMixin,
    HarnessStartingRecordsMixin,
    viewsets.ViewSet,
):
    """The environments surface: list, delete, and start a simulation.

    An environment is the job that built it (the world itself lives in object
    storage, addressed from the job's metadata), so these endpoints project the
    same rows the harness-jobs API serves. They exist separately because the
    list needs a row, not a run: the jobs list returns every event, receipt and
    stage-output payload for up to a hundred jobs, which is a detail document
    repeated a hundred times.

    Running and grading a simulation are deliberately not here. ``run`` starts
    one and returns 202; progress is read from the job.
    """

    permission_classes = [IsAuthenticated]
    pagination_class = ExtendedPageNumberPagination

    def _scoped_jobs(
        self, request, *, designs: bool = False, adaptations: bool = False
    ):
        # The environments workspace is the page of a design and of an adaptation as well.
        # A design is listed, read and renamed like an environment; an adaptation is only
        # read (the composition it produces is the environment that gets listed). Neither
        # takes an environment action: neither has an agent to run or evaluate. Without
        # adaptations, an adaptation in review is listed until it's done; see LISTED.
        jobs = (
            scope_jobs(
                environment_jobs().filter(organization=request_organization(request)),
                request,
            )
            if adaptations
            else listed_environments(request)
        )
        if not designs:
            from simulate.services.harness_designs import DESIGN_JOBS

            jobs = jobs.exclude(DESIGN_JOBS)
        return jobs

    def _queryset(self, request, *, designs: bool = False, adaptations: bool = False):
        return annotate_for_list(
            self._scoped_jobs(request, designs=designs, adaptations=adaptations)
        )

    def _job(self, request, pk, *, designs: bool = False, adaptations: bool = False):
        identifier = _uuid_or_none(pk)
        if identifier is None:
            return None
        return (
            self._scoped_jobs(request, designs=designs, adaptations=adaptations)
            .filter(id=identifier)
            .first()
        )

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(
                refusal_body(exc, self.request),
                status=exc.status_code,
                headers=exc.headers(),
            )
        response = _usage_limit_response(exc)
        if response is not None:
            return response
        return super().handle_exception(exc)

    def _not_found(self):
        return Response(
            {"detail": "Environment not found"}, status=status.HTTP_404_NOT_FOUND
        )

    @viewer_denied("compare secrets")
    @action(
        detail=True,
        methods=["post"],
        url_path="secrets/compare",
        throttle_classes=[HarnessSecretCompareThrottle],
    )
    @validated_request(
        request_serializer=HarnessSecretCompareSerializer,
        responses={200: HarnessSecretCompareResponseSerializer},
        reject_unknown_fields=True,
    )
    def secret_compare(self, request, pk=None):
        from simulate.services.harness_agent_versions import compare_credentials

        environment = self._job(request, pk)
        if environment is None:
            return self._not_found()
        return Response(
            compare_credentials(
                environment=environment, secret_values=request.validated_data["values"]
            ).statuses
        )

    @validated_request(responses={200: HarnessVersionsSerializer})
    @action(detail=True, methods=["get"], url_path="versions")
    def versions(self, request, pk=None):
        """Every agent, environment and suite version of this environment, read-only."""
        # The flag outranks every other 404, so a disabled feature reads as disabled.
        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(_all_versions(request, job))

    @validated_request(responses={200: HarnessLockPreviewSerializer})
    @action(
        detail=True,
        methods=["get"],
        url_path="versions/lock-preview",
        url_name="lock_preview",
    )
    def lock_preview(self, request, pk=None):
        """Whether the default environment and suite versions can be locked now, why
        not, and the train and test splits a lock would give. It plans as the lock does,
        so it reads the default run's environment contract and scenario documents by
        design, and the agent version's facts its bundle key needs, never its
        credential blob; the versions list stays off them."""
        from simulate.services.harness_versioning.locked_versions import lock_preview

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(lock_preview(job))

    @validated_request(responses={200: HarnessSplitBoardSerializer})
    @action(
        detail=True,
        methods=["get"],
        url_path="versions/lock-split",
        url_name="lock_split",
    )
    def lock_split(self, request, pk=None):
        """The default pair's tasks and the split each has or would get at lock: fixed
        by an earlier lock, picked by a user, or the lock's own pick."""
        from simulate.services.harness_versioning.locked_versions import split_board

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(split_board(job))

    @viewer_denied("move a task between train and test")
    @validated_request(
        request_serializer=HarnessChooseSplitSerializer,
        responses={
            200: HarnessSplitBoardSerializer,
            409: HarnessLockRefusalSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="versions/lock-split/choose",
        url_name="lock_split_choose",
    )
    def lock_split_choose(self, request, pk=None):
        """Move one task to train or test before the pair is locked (split null gives it
        back to the lock's pick). A task an earlier lock fixed never moves."""
        from simulate.services.harness_versioning.locked_versions import choose_split

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(
            choose_split(
                job,
                request.validated_data["scenario_id"],
                request.validated_data["split"],
                user=request.user,
            )
        )

    @validated_request(
        query_serializer=HarnessVersionDiffQuerySerializer,
        responses={200: HarnessVersionDiffSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=(r"versions/(?P<piece>[a-z]+)/(?P<version_id>[0-9a-fA-F-]{36})/diff"),
    )
    def version_diff(self, request, pk=None, piece=None, version_id=None):
        """What one version changed, against its parent or the ``against`` version."""
        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        identifier = _uuid_or_none(version_id)
        if identifier is None:
            raise version_reads.version_not_found()
        against = request.validated_query_data.get("against")
        return Response(version_reads.version_diff(job, piece, identifier, against))

    @viewer_denied("change an environment's default version")
    @validated_request(
        request_serializer=HarnessDefaultMoveSerializer,
        responses={
            200: HarnessVersionsSerializer,
            202: HarnessDefaultMoveValidatingSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=(
            r"versions/(?P<piece>[a-z]+)/(?P<version_id>[0-9a-fA-F-]{36})/default"
        ),
    )
    def move_default(self, request, pk=None, piece=None, version_id=None):
        """Make an agent, environment or suite version the default; returns every
        version. An agent move that waits for its pairing to validate is a 202."""
        from simulate.services.harness_versioning.versions import (
            MOVABLE_PIECES,
            move_agent_default,
            move_default,
        )

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        identifier = _uuid_or_none(version_id)
        if piece not in MOVABLE_PIECES or identifier is None:
            raise version_reads.version_not_found()
        expected_default_id = request.validated_data["expected_default_id"]
        if piece != "agent":
            moved = move_default(
                job,
                piece,
                identifier,
                expected_default_id=expected_default_id,
                user=request.user,
            )
            return Response(_all_versions(request, moved))
        moved, validation = move_agent_default(
            job, identifier, expected_default_id=expected_default_id, user=request.user
        )
        if validation is None or validation.ready:
            return Response(_all_versions(request, moved))
        return Response(
            {
                "versions": _all_versions(request, moved),
                "validation": validation.as_view(),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @viewer_denied("lock versions")
    @validated_request(
        request_serializer=HarnessLockVersionSerializer,
        responses={
            200: HarnessVersionsSerializer,
            409: HarnessLockRefusalSerializer,
            422: HarnessLockRefusalSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="versions/lock")
    def lock_version(self, request, pk=None):
        """Lock the default environment and suite versions with train and test splits;
        returns every version and the locked-version history: every locked one plus
        the newest unlocked ones."""
        from simulate.services.harness_versioning.locked_versions import lock_version

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        locked = lock_version(
            job,
            environment_version_id=request.validated_data["environment_version_id"],
            suite_version_id=request.validated_data["suite_version_id"],
            user=request.user,
        )
        return Response(_all_versions(request, locked))

    @viewer_denied("unlock versions", advice="Ask a workspace admin or owner.")
    @validated_request(
        request_serializer=HarnessUnlockVersionSerializer,
        responses={
            200: HarnessVersionsSerializer,
            403: HarnessUnlockForbiddenSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="versions/unlock")
    def unlock_version(self, request, pk=None):
        """Unlock a locked version, as a workspace admin or owner. Its versions, splits and
        scores stay; returns every version and the locked-version history: every
        locked one plus the newest unlocked ones."""
        from simulate.services.harness_versioning.locked_versions import unlock_version

        # Not behind the versioning flag: a locked version blocks deletion either way.
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        unlocked = unlock_version(
            job, request.validated_data["locked_version_id"], user=request.user
        )
        return Response(_all_versions(request, unlocked))

    def _agent_version(self, job, version_id):
        """One agent version of this environment's agent, or a 404."""
        identifier = _uuid_or_none(version_id)
        found = (
            version_reads._agent_versions(job, [identifier])
            if identifier is not None
            else []
        )
        if not found:
            raise version_reads.version_not_found()
        return found[0]

    @viewer_denied("discard an agent version")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: HarnessVersionsSerializer},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"versions/agent/(?P<version_id>[0-9a-fA-F-]{36})/discard",
    )
    def discard_agent_version(self, request, pk=None, version_id=None):
        """Set an agent version aside; returns every version."""
        from simulate.services.harness_agent_versions import (
            discard_agent_version,
            require_environments_version,
        )

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        version = self._agent_version(job, version_id)
        require_environments_version(job, version)
        discard_agent_version(version, by_environment=job.id)
        return Response(_all_versions(request, job))

    @viewer_denied("retry an agent version check")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={202: HarnessVersionsSerializer},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"versions/agent/(?P<version_id>[0-9a-fA-F-]{36})/retry",
    )
    def retry_agent_version(self, request, pk=None, version_id=None):
        """Check an agent version whose check failed again; returns every version."""
        from simulate.services.harness_agent_versions import (
            require_environments_version,
            retry_preflight,
        )

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        version = self._agent_version(job, version_id)
        require_environments_version(job, version)
        retry_preflight(version)
        return Response(_all_versions(request, job), status=status.HTTP_202_ACCEPTED)

    @viewer_denied("create an agent version")
    @validated_request(
        request_serializer=HarnessAgentVersionCreateSerializer,
        responses={202: HarnessAgentCredentialsResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="versions/agent")
    def create_agent_version(self, request, pk=None):
        """A new agent version from an upload, a prompt edit or a settings edit; it is
        checked next, then made this environment's default unless make_default is
        false. A coding agent key pushes only an upload, never made the default."""
        from simulate.services.harness_agent_changes import change_agent_source

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        change = dict(request.validated_data)
        if coding_agent_key(request) is not None:
            if "archive_artifact_id" not in change:
                # The loop is built for uploaded-folder agents; their prompt and
                # settings stay with people.
                raise PermissionDenied(
                    "A coding agent key can push only an uploaded folder",
                    code="coding_agent_candidate_unsupported",
                )
            # Shipping a version stays with people; a coding agent pushes candidates.
            if change.get("make_default"):
                raise PermissionDenied(
                    "A coding agent key cannot make a version the default",
                    code="coding_agent_cannot_ship",
                )
            change["make_default"] = False
        version = change_agent_source(job, **change, user=request.user)
        job.refresh_from_db(fields=["agent_version"])
        return Response(
            {"agent_version": version_reads.agent_version_item(job, version)},
            status=status.HTTP_202_ACCEPTED,
        )

    @viewer_denied("change whether an environment follows production")
    @validated_request(
        request_serializer=HarnessAgentPolicySerializer,
        responses={
            200: HarnessAgentPolicyResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
            502: ApiErrorWithDetailsResponseSerializer,
            503: ApiErrorWithDetailsResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="agent-policy")
    def agent_policy(self, request, pk=None):
        """Follow the agent's production version, or pin this environment to one."""
        from simulate.services.agent_versions import set_environment_policy
        from simulate.services.harness_agent_versions import environment_policy

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        locked = set_environment_policy(
            job, user=request.user, **request.validated_data
        )
        version = (
            AgentVersion.no_workspace_objects.filter(id=locked.agent_version_id).first()
            if locked.agent_version_id is not None
            else None
        )
        return Response(
            HarnessAgentPolicyResponseSerializer(
                {
                    "policy": environment_policy(locked),
                    "agent_version": (
                        version_reads.agent_version_item(locked, version)
                        if version is not None
                        else None
                    ),
                }
            ).data
        )

    @validated_request(responses={200: HarnessSuiteMemberSerializer(many=True)})
    @action(
        detail=True,
        methods=["get"],
        url_path=r"versions/suite/(?P<version_id>[0-9a-fA-F-]{36})/members",
    )
    def suite_members(self, request, pk=None, version_id=None):
        """The scenarios in one suite version, by number, each with the Error Feed
        issue it came from, if any; a coding agent's read leaves out the held-back
        cases."""
        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        identifier = _uuid_or_none(version_id)
        if identifier is None:
            raise version_reads.version_not_found()
        hidden = _held_back_from(request, job, identifier)
        members = members_without(version_reads.suite_members(job, identifier), hidden)
        return Response(_with_issues(job, members))

    @validated_request(
        query_serializer=HarnessSuiteMembersQuerySerializer,
        responses={200: HarnessSuiteMemberPageSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"versions/suite/(?P<version_id>[0-9a-fA-F-]{36})/members/page",
    )
    def suite_member_page(self, request, pk=None, version_id=None):
        """One page of a suite version's members matching the search, as
        ``suite_members`` lists them; ``total`` counts every match."""
        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        identifier = _uuid_or_none(version_id)
        if identifier is None:
            raise version_reads.version_not_found()
        # As the run plan: a split would tell a coding agent its held-back cases.
        refuse_coding_agent_split(request, request.validated_query_data.get("split"))
        hidden = _held_back_from(request, job, identifier)
        page = version_reads.suite_member_page(
            job, identifier, hidden=hidden, **request.validated_query_data
        )
        return Response({**page, "items": _with_issues(job, page["items"])})

    @validated_request(
        request_serializer=HarnessVerifyCreateSerializer,
        responses={202: HarnessVerifyCreateResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="verify")
    def verify(self, request, pk=None):
        """Verify an agent version on the held-back cases, in a run no user read shows.
        Its live or completed verify is final: asking again returns it. After one that
        failed or was canceled, asking again starts a new one."""
        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        run = start_verify(job, **request.validated_data)
        return Response(
            {"verify_id": str(run.id), "state": run.state},
            status=status.HTTP_202_ACCEPTED,
        )

    @validated_request(responses={200: HarnessVerifyResultSerializer})
    @action(
        detail=True,
        methods=["get"],
        url_path=r"verify/(?P<verify_id>[0-9a-fA-F-]{36})",
        url_name="verify-detail",
    )
    def verify_detail(self, request, pk=None, verify_id=None):
        """How the verified version did on the held-back cases, as counts only."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        identifier = _uuid_or_none(verify_id)
        run = verify_run(job, identifier) if identifier is not None else None
        if run is None:
            raise NotFound("Verify not found")
        return Response(verify_result(run))

    @validated_request(
        responses={200: HarnessActorListSerializer},
        operation_id="simulate_api_harness-environments_actors",
    )
    @action(detail=True, methods=["get"], url_path="actors")
    def actors(self, request, pk=None):
        """The environment's cast as the next run would use it: the draft's when there is one."""
        version_reads.require_versioning()
        version_reads.require_actors()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(harness_actor_reads.read_actors(job))

    @viewer_denied("change actors")
    @validated_request(
        request_serializer=HarnessActorWriteSerializer,
        responses={200: HarnessActorWrittenSerializer},
        request_methods=["POST"],
        reject_unknown_fields=True,
        validation_error_response=_actor_write_refused,
        operation_id="simulate_api_harness-environments_create_actor",
    )
    @actors.mapping.post
    def create_actor(self, request, pk=None):
        """Add one actor to the environment's draft; the saved version is unchanged until the draft is saved."""
        return self._actor_edit(request, pk, op="create")

    @validated_request(
        query_serializer=HarnessActorViewQuerySerializer,
        responses={200: HarnessActorViewSerializer},
        operation_id="simulate_api_harness-environments_actor_view",
    )
    @action(detail=True, methods=["get"], url_path=r"actors/(?P<actor_id>[^/]{1,64})")
    def actor_detail(self, request, pk=None, actor_id=None):
        """What one actor sees and may do, optionally in one scenario, and what it never sees."""
        version_reads.require_versioning()
        version_reads.require_actors()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(
            harness_actor_view.actor_view(
                job,
                actor_id,
                scenario_key=request.validated_query_data.get("scenario_key"),
            )
        )

    @viewer_denied("change actors")
    @validated_request(
        request_serializer=HarnessActorWriteSerializer,
        responses={200: HarnessActorWrittenSerializer},
        request_methods=["PUT"],
        reject_unknown_fields=True,
        validation_error_response=_actor_write_refused,
        operation_id="simulate_api_harness-environments_replace_actor",
    )
    @actor_detail.mapping.put
    def replace_actor(self, request, pk=None, actor_id=None):
        """Replace one actor in the draft, as a whole record or as changes to it; its id never changes."""
        return self._actor_edit(request, pk, op="replace", actor_id=actor_id)

    @viewer_denied("change actors")
    @validated_request(
        query_serializer=HarnessActorDeleteQuerySerializer,
        responses={200: HarnessActorWrittenSerializer},
        request_methods=["DELETE"],
        operation_id="simulate_api_harness-environments_delete_actor",
    )
    @actor_detail.mapping.delete
    def delete_actor(self, request, pk=None, actor_id=None):
        """Take one actor out of the draft; refused while a scenario includes it."""
        return self._actor_edit(request, pk, op="delete", actor_id=actor_id)

    @viewer_denied("change actors")
    @validated_request(
        request_serializer=HarnessActorValidateSerializer,
        responses={200: HarnessActorValidationSerializer},
        request_methods=["POST"],
        reject_unknown_fields=True,
        validation_error_response=_actor_check_refused,
        operation_id="simulate_api_harness-environments_validate_actor",
    )
    # Beside `actors/`, not under it: an actor's id may be any word, `validate` included.
    @action(detail=True, methods=["post"], url_path="actor-validation")
    def validate_actor(self, request, pk=None):
        """What a create, replace or removal of one actor would say, writing nothing: its problems, the actions it
        would share that `share_actions` does not confirm, the id a create gets, and how far it is over the bound."""
        version_reads.require_versioning()
        version_reads.require_actors()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        data = request.validated_data
        changes = data.get("changes")
        if changes is not None:
            # Judged against the record's bounds here, so a value out of them is a problem on its field.
            strict = HarnessActorChangesSerializer(data=request.data.get("changes"))
            if not strict.is_valid():
                return _actor_check_refused({"changes": strict.errors})
            changes = strict.validated_data
        return Response(
            harness_actors.check_actor_edit(
                job,
                op=data["op"],
                actor_id=data.get("actor_id"),
                body=None,
                changes=changes,
                new_id=data.get("id"),
                user=request.user,
                expected_revision=None,
                share_actions=data.get("share_actions"),
            )
        )

    @viewer_denied("change actor limits")
    @validated_request(
        request_serializer=HarnessActorLimitsWriteSerializer,
        responses={200: HarnessActorListSerializer},
        request_methods=["PUT"],
        reject_unknown_fields=True,
        validation_error_response=_limits_refused,
        operation_id="simulate_api_harness-environments_actor_limits",
    )
    @action(detail=True, methods=["put"], url_path="actor-limits")
    def actor_limits(self, request, pk=None):
        """Set the environment's actor limits in its draft (each a number, or null for no limit) and its actors' model."""
        version_reads.require_versioning()
        version_reads.require_actors()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        limits: ActorLimits = request.validated_data.get("limits") or ActorLimits()
        return Response(
            harness_actors.write_actor_limits(
                job,
                limits=limits,
                user=request.user,
                expected_revision=request.validated_data.get("expected_revision"),
            )
        )

    @viewer_denied("change observability")
    @primary_required
    @validated_request(
        request_serializer=HarnessEnvironmentObservabilityRequestSerializer,
        responses={
            200: AgentDefinitionEditResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ProductionProjectConflictResponseSerializer,
        },
        request_methods=["PUT"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_observability",
    )
    @action(detail=True, methods=["put"], url_path="observability")
    def observability(self, request, pk=None):
        """Toggle observability or link a tracing project for this environment's own agent."""
        from django.db import transaction

        from simulate.services.harness_environment import (
            resolve_environment_agent_id,
        )
        from simulate.services.hosted_harness import HostedHarnessError
        from simulate.services.production_project import (
            ProductionProjectConflict,
            ProductionProjectError,
            apply_production_project_selection,
            conflict_body,
            extract_project_selection,
            lock_org_project_links,
            lock_project_row,
        )
        from simulate.views.agent_definition import lock_request_agent
        from tfc.routers import force_primary
        from tracer.services.observability_switch import (
            ObservabilityProjectError,
            ObservabilityRefused,
            observability_is_on,
            set_agent_observability,
        )
        from tracer.services.observability_switch import (
            refusal_body as obs_refusal_body,
        )

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        agent_id = resolve_environment_agent_id(job)
        if agent_id is None:
            return self._not_found()

        validated = dict(request.validated_data)
        project_selection = extract_project_selection(validated, request.data)
        request_org = request_organization(request)
        if request_org is None:
            return self._not_found()
        try:
            with force_primary(), transaction.atomic():
                if (
                    project_selection.has_any
                    or validated.get("observability_enabled") is True
                ):
                    lock_org_project_links(request_org.pk)
                    if project_selection.project_id is not None:
                        lock_project_row(request_org.pk, project_selection.project_id)
                agent, workspace = lock_request_agent(request, agent_id, editing=True)
                if validated.get("observability_enabled") is False:
                    set_agent_observability(
                        agent_definition=agent,
                        enabled=False,
                        user_id=str(request.user.id),
                        organization=agent.organization,
                        workspace=agent.workspace,
                    )
                if project_selection.has_any:
                    apply_production_project_selection(
                        agent_definition=agent,
                        selection=project_selection,
                        workspace=workspace,
                        user_id=str(request.user.id),
                        existing_agent=False,
                        allow_environment_owned=True,
                    )
                if validated.get("observability_enabled") is True:
                    set_agent_observability(
                        agent_definition=agent,
                        enabled=True,
                        user_id=str(request.user.id),
                        organization=agent.organization,
                        workspace=agent.workspace,
                    )
                if "observability_enabled" in validated:
                    state = observability_is_on(agent)
                    pks = {
                        v.pk
                        for v in (agent.active_version, agent.latest_version)
                        if v is not None
                    }
                    locked_versions = (
                        AgentVersion.no_workspace_objects.select_for_update()
                        .filter(pk__in=pks)
                        .order_by("pk")
                    )
                    for v_pk, raw in locked_versions.values_list(
                        "pk", "configuration_snapshot"
                    ):
                        snapshot = dict(raw) if isinstance(raw, dict) else {}
                        snapshot["observability_enabled"] = state
                        AgentVersion.no_workspace_objects.filter(pk=v_pk).update(
                            configuration_snapshot=snapshot
                        )
            return Response(
                {
                    "message": "Agent observability updated successfully",
                    "agent": AgentDefinitionResponseSerializer(agent).data,
                },
                status=status.HTTP_200_OK,
            )
        except HostedHarnessError as exc:
            return Response(
                build_error_envelope(
                    exc.message,
                    status_code=exc.status_code,
                    code=exc.code,
                ),
                status=exc.status_code,
            )
        except AgentDefinition.DoesNotExist:
            return self._not_found()
        except ObservabilityRefused as error:
            return Response(obs_refusal_body(error), status=status.HTTP_400_BAD_REQUEST)
        except ObservabilityProjectError as error:
            return Response(
                build_error_envelope(
                    str(error), status_code=status.HTTP_400_BAD_REQUEST
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        except ProductionProjectConflict as error:
            return Response(conflict_body(error), status=status.HTTP_409_CONFLICT)
        except ProductionProjectError as error:
            return Response(
                build_error_envelope(
                    str(error), status_code=status.HTTP_400_BAD_REQUEST
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

    @viewer_denied("change actors")
    @validated_request(
        request_serializer=HarnessActorUnresolvedAcceptSerializer,
        responses={200: HarnessActorListSerializer},
        request_methods=["POST"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_accept_unresolved",
    )
    @action(detail=True, methods=["post"], url_path="actor-unresolved/accept")
    def accept_unresolved(self, request, pk=None):
        """Accept the cast as written for one policy point the builder could not model."""
        version_reads.require_versioning()
        version_reads.require_actors()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(
            harness_actors.accept_unresolved(
                job,
                policy=request.validated_data["policy"],
                user=request.user,
                expected_revision=request.validated_data.get("expected_revision"),
            )
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="files",
        parser_classes=[MultiPartParser],
    )
    @validated_request(
        request_serializer=HarnessEnvironmentFileUploadSerializer,
        responses={200: HarnessEnvironmentFileUploadedSerializer},
        validation_error_response=_upload_refused,
        operation_id="simulate_api_harness-environments_upload_file",
    )
    def upload_file(self, request, pk=None):
        """Put one uploaded file into the environment's draft under its kind; the cast's knowledge sources then list
        it, for picking per actor."""
        version_reads.require_versioning()
        version_reads.require_actors()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        data = request.validated_data
        upload = data["file"]
        cast, path = harness_actor_uploads.upload_environment_file(
            job,
            kind=data["kind"],
            name=str(upload.name or ""),
            # Read one byte past the bound, so a larger file is refused without reading all of it.
            content=upload.read(UPLOAD_MAX_BYTES + 1),
            user=request.user,
            expected_revision=data.get("expected_revision"),
            role=data.get("role"),
        )
        return Response({**cast, "uploaded_path": path})

    @action(detail=True, methods=["post"], url_path="files/role")
    @validated_request(
        request_serializer=HarnessEnvironmentFileRoleSerializer,
        responses={200: HarnessActorListSerializer},
        operation_id="simulate_api_harness-environments_file_role",
    )
    def file_role(self, request, pk=None):
        """Give one attached file its role in the environment's draft: a policy, seed records, or evaluator-only
        (kept from the agent and every actor)."""
        version_reads.require_versioning()
        version_reads.require_actors()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        data = request.validated_data
        return Response(
            harness_file_roles.set_file_role(
                job,
                path=data["path"],
                role=data["role"],
                user=request.user,
                expected_revision=data.get("expected_revision"),
            )
        )

    def _actor_edit(self, request, pk, *, op, actor_id=None):
        version_reads.require_versioning()
        version_reads.require_actors()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        data = (
            request.validated_query_data if op == "delete" else request.validated_data
        )
        return Response(
            harness_actors.write_actor_edit(
                job,
                op=op,
                actor_id=actor_id,
                body=data.get("actor"),
                changes=data.get("changes"),
                new_id=data.get("id"),
                user=request.user,
                expected_revision=data.get("expected_revision"),
                share_actions=data.get("share_actions"),
            )
        )

    @validated_request(responses={200: HarnessDraftsSerializer})
    @action(detail=True, methods=["get"], url_path="drafts")
    def drafts(self, request, pk=None):
        """The environment's unsaved changes, for the Save bar."""
        from simulate.services.harness_versioning.drafts import list_drafts

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(list_drafts(job))

    @viewer_denied("edit the environment's contract")
    @validated_request(
        request_serializer=HarnessHandEditRequestSerializer,
        responses={200: HarnessDraftsSerializer, **_HAND_EDIT_RESPONSES},
        request_methods=["POST"],
        reject_unknown_fields=True,
        validation_error_response=_hand_edit_refused,
        operation_id="simulate_api_harness-environments_hand_edit",
    )
    @action(detail=True, methods=["post"], url_path="drafts/hand-edits")
    def hand_edit(self, request, pk=None):
        """Change a rule, a use case, the objective or a tool's text by hand, in the environment's draft; returns the
        drafts. Makes no model call and no usage."""
        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        data = request.validated_data
        return Response(
            harness_hand_edits.edit_contract(
                job,
                kind=data["kind"],
                op=data["op"],
                key=data.get("key"),
                text=data.get("text"),
                tool_fields=data.get("tool_fields"),
                user=request.user,
                expected_revision=data["expected_revision"],
            )
        )

    @viewer_denied("edit the environment's contract")
    @validated_request(
        request_serializer=HarnessHandEditUndoSerializer,
        responses={200: HarnessDraftsSerializer, **_HAND_EDIT_RESPONSES},
        request_methods=["POST"],
        reject_unknown_fields=True,
        validation_error_response=_hand_edit_refused,
        operation_id="simulate_api_harness-environments_undo_hand_edit",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"drafts/hand-edits/(?P<edit_id>[0-9a-f]{32})/undo",
    )
    def undo_hand_edit(self, request, pk=None, edit_id=None):
        """Undo one hand edit: what it replaced comes back where it was; returns the drafts."""
        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(
            harness_hand_edits.undo_hand_edit(
                job,
                edit_id,
                user=request.user,
                expected_revision=request.validated_data["expected_revision"],
            )
        )

    @validated_request(responses={200: HarnessSourceCapabilitiesSerializer})
    @action(detail=True, methods=["get"], url_path="sources/capabilities")
    def source_capabilities(self, request, pk=None):
        """Formats, limits, and the draft basis for adding sources."""
        from simulate.services.harness_sources import source_capabilities

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(source_capabilities(job))

    @validated_request(responses={200: HarnessSourceSummarySerializer})
    @action(detail=True, methods=["get"], url_path="sources")
    def sources(self, request, pk=None):
        """The secret-safe source summary from the current draft or version."""
        from simulate.services.harness_sources import source_summary

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        from simulate.services.harness_source_reviews import require_source_scope

        scope = (
            None
            if coding_agent_key(request)
            else require_source_scope(request, write=False)
        )
        return Response(source_summary(job, reviewer_scope=scope))

    @validated_request(
        responses={200: HarnessUpstreamSourceChangesSerializer},
        operation_id="simulate_api_harness-environments_upstream_source_changes",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"sources/(?P<source_id>[A-Za-z0-9_-]{1,128})/changes",
    )
    def upstream_source_changes(self, request, pk=None, source_id=None):
        """What changed in a Knowledge Base source's file since it was accepted, and the
        scenarios that cite a part no longer in it."""
        from simulate.services.harness_source_refresh import source_changes_for
        from simulate.services.harness_source_reviews import require_source_scope

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        scope = require_source_scope(request, write=False)
        return Response(source_changes_for(request, job, source_id, scope))

    @viewer_denied("refresh environment sources")
    @validated_request(
        request_serializer=HarnessUpstreamSourceAcceptSerializer,
        responses={202: HarnessUpstreamSourceAcceptPendingSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_accept_upstream_source_changes",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"sources/(?P<source_id>[A-Za-z0-9_-]{1,128})/changes/accept",
    )
    def accept_upstream_source_changes(self, request, pk=None, source_id=None):
        """Apply the ticked changes; they are accepted and saved as new versions in the
        background. Poll the returned review."""
        from simulate.services.harness_source_refresh import request_source_refresh
        from simulate.services.harness_source_reviews import require_source_scope

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        scope = require_source_scope(request, write=True)
        body = request.validated_data
        result = request_source_refresh(
            request,
            job,
            source_id,
            scope,
            accepted=body["accepted"],
            expected_environment_version_id=body["expected_environment_version_id"],
            upstream_file_id=body["upstream_file_id"],
        )
        return Response(result, status=status.HTTP_202_ACCEPTED)

    @viewer_denied("prepare environment sources")
    @validated_request(
        request_serializer=HarnessSourcePrepareSerializer,
        responses={200: HarnessSourcePrepareResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="sources/imports/prepare")
    def prepare_source_import(self, request, pk=None):
        """Capture authorized KB bytes and prepare a source review."""
        from simulate.services.harness_sources import (
            prepare_source_import,
            reprepare_environment_import,
        )

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = request.validated_data
        if "import_ref" in body:
            return Response(
                reprepare_environment_import(request, job, body, body["expected_draft"])
            )
        return Response(
            prepare_source_import(
                request,
                job,
                body["selection"],
                target_table=body.get("target_table"),
                expected_environment_version_id=body["expected_environment_version_id"],
                expected_draft=body["expected_draft"],
            )
        )

    @viewer_denied("prepare environment source uploads")
    @validated_request(
        request_serializer=HarnessSourceUploadPrepareSerializer,
        responses={200: HarnessSourcePrepareResponseSerializer},
        reject_unknown_fields=True,
        field_inspectors=[HarnessSourceFileListInspector],
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="sources/uploads/prepare",
        parser_classes=[MultiPartParser, FormParser],
    )
    def prepare_source_upload(self, request, pk=None):
        """Capture one direct upload and prepare the same source review."""
        from simulate.services.harness_sources import (
            prepare_upload_import,
            reprepare_environment_import,
        )

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = request.validated_data
        expected_draft = {
            "id": body.get("expected_draft_id"),
            "revision": body["expected_draft_revision"],
        }
        if "import_ref" in body:
            return Response(
                reprepare_environment_import(request, job, body, expected_draft)
            )
        return Response(
            prepare_upload_import(
                job,
                body["files"],
                target_table=body.get("target_table"),
                purpose=body.get("purpose"),
                expected_environment_version_id=body["expected_environment_version_id"],
                expected_draft=expected_draft,
            )
        )

    @viewer_denied("accept environment sources")
    @validated_request(
        request_serializer=HarnessSourceAcceptSerializer,
        responses={
            200: HarnessSourceAcceptResponseSerializer,
            202: HarnessSourceAcceptPendingSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="sources/imports/accept")
    def accept_source_import(self, request, pk=None):
        """Accept a prepared review into the existing Environment draft."""
        from simulate.services.harness_sources import accept_source_import

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = request.validated_data
        result = accept_source_import(
            request,
            job,
            import_ref=body["import_ref"],
            review=body["review"],
            expected_environment_version_id=body["expected_environment_version_id"],
            expected_draft=body["expected_draft"],
            expected_draft_digest=body["expected_draft_digest"],
            expected_revision=body.get("expected_revision"),
            idempotency_key=body.get("idempotency_key"),
        )
        # Accepting runs in the background; the review carries the receipt once done.
        pending = result.get("state") == "accepting"
        return Response(result, status=202 if pending else 200)

    @validated_request(responses={200: HarnessDraftReviewSerializer})
    @action(detail=True, methods=["get"], url_path="drafts/review")
    def drafts_review(self, request, pk=None):
        """Every change the open drafts make, item by item, with the decision taken on each. No writes."""
        from simulate.services.harness_versioning.review import draft_review

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        review = draft_review(job)
        if getattr(request, "mcp_response", False):
            return Response(compact_review(review))
        return Response(review)

    @validated_request(
        request_serializer=HarnessReviewDecisionsSerializer,
        responses={200: HarnessDraftReviewSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="drafts/review/decisions")
    def drafts_review_decisions(self, request, pk=None):
        """Accept or reject changes, one by id, all of a kind, or every remaining one; returns the review."""
        from simulate.services.harness_versioning.review import record_decisions

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = request.validated_data
        review = record_decisions(
            job,
            body["decisions"],
            expected_revisions=body["expected_revisions"],
            user=request.user,
        )
        if getattr(request, "mcp_response", False):
            return Response(compact_review(review))
        return Response(review)

    @validated_request(
        request_serializer=HarnessDraftValidateSerializer,
        responses={
            200: HarnessDraftValidateResponseSerializer,
            202: HarnessDraftValidateResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="drafts/validate")
    def validate_drafts(self, request, pk=None):
        """Build candidate versions from the reviewed drafts and start validating them; 202 while it runs."""
        from simulate.services.harness_versioning.candidates import validate_drafts

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = request.validated_data
        result, running = validate_drafts(
            job,
            expected_revisions=body["expected_revisions"],
            expected_review_digest=body.get("expected_review_digest"),
            user=request.user,
        )
        return Response(
            result, status=status.HTTP_202_ACCEPTED if running else status.HTTP_200_OK
        )

    @validated_request(
        responses={200: HarnessSourceChangesSerializer},
        operation_id="simulate_api_harness-environments_source_changes",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"versions/environment/(?P<version_id>[0-9a-fA-F-]{36})/source-changes",
    )
    def source_changes(self, request, pk=None, version_id=None):
        """The rules and files this environment version changed that cases cite, with the cases citing each."""
        from simulate.services.harness_scenario_actions import source_changes

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(source_changes(job, version_id))

    @validated_request(
        request_serializer=HarnessScenarioValidateSerializer,
        responses={
            200: HarnessScenarioValidateResponseSerializer,
            202: HarnessScenarioValidateResponseSerializer,
        },
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_validate_scenarios",
    )
    @action(detail=True, methods=["post"], url_path="scenarios/validate")
    def validate_scenarios(self, request, pk=None):
        """Prove every scenario of the pair again; 202 while it runs, never refused while one is live."""
        from simulate.services.harness_scenario_actions import validate_scenarios

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body, code = validate_scenarios(job, request.validated_data)
        return Response(body, status=code)

    @validated_request(
        query_serializer=HarnessScenarioValidationQuerySerializer,
        responses={200: HarnessScenarioValidationStatusSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_validation_status",
    )
    @validate_scenarios.mapping.get
    def validation_status(self, request, pk=None):
        """Where one scenario validation got to, and whether it recorded its proofs."""
        from simulate.services.harness_scenario_actions import validation_status

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(validation_status(job, request.validated_query_data["job_id"]))

    @validated_request(
        responses={200: HarnessScenarioRunningValidationSerializer},
        operation_id="simulate_api_harness-environments_running_validation",
    )
    @action(detail=True, methods=["get"], url_path="scenarios/validate/running")
    def running_validation(self, request, pk=None):
        """The default pair's validation still running, so a page opened after it started follows it; and how many
        cases a Validate of those not yet proved would prove."""
        from simulate.services.harness_scenario_actions import running_validation

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(running_validation(job))

    @validated_request(
        request_serializer=HarnessScenarioArchiveSerializer,
        responses={200: HarnessScenarioLifecycleResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_archive_scenario",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"scenarios/(?P<key>[^/]{1,255})/archive",
    )
    def archive_scenario(self, request, pk=None, key=None):
        """Take a scenario out of future runs, keeping its identity, runs and evidence."""
        from simulate.services.harness_scenario_actions import archive_scenario

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(
            archive_scenario(
                job,
                key,
                reason=request.validated_data.get("reason") or "",
                user=request.user,
            )
        )

    @validated_request(
        query_serializer=HarnessScenarioRecordsQuerySerializer,
        responses={200: HarnessScenarioRecordsResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_scenario_records",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"scenarios/(?P<key>[^/]{1,255})/records",
    )
    def scenario_records(self, request, pk=None, key=None):
        """Seeded rows of one table, to pick a real record for a case whose record is missing. No writes."""
        from simulate.services.harness_scenario_sources import seed_records

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(seed_records(job, request.validated_query_data["table"]))

    @validated_request(
        request_serializer=HarnessScenarioRestoreSerializer,
        responses={200: HarnessScenarioLifecycleResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_restore_scenario",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"scenarios/(?P<key>[^/]{1,255})/restore",
    )
    def restore_scenario(self, request, pk=None, key=None):
        """Bring an archived scenario back: at once when the saved suite still holds it, else as a draft."""
        from simulate.services.harness_scenario_actions import restore_scenario

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(restore_scenario(job, key, user=request.user))

    @validated_request(
        responses={200: HarnessScenarioRevisionsSerializer},
        operation_id="simulate_api_harness-environments_scenario_revisions",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"scenarios/(?P<key>[^/]{1,255})/revisions",
    )
    def scenario_revisions(self, request, pk=None, key=None):
        """Each distinct content of a scenario across saved suite versions, newest first."""
        from simulate.services.harness_scenario_actions import scenario_revisions

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(scenario_revisions(job, key))

    @viewer_denied("archive scenarios")
    @validated_request(
        request_serializer=HarnessScenarioBulkArchiveSerializer,
        responses={200: HarnessScenarioBulkArchiveResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_archive_scenarios",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path="scenarios/archive",
    )
    def bulk_archive_scenarios(self, request, pk=None):
        """Archive up to 50 scenarios in one request, returning archived rows and per-key skips."""
        from simulate.services.harness_scenario_actions import archive_scenarios

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = request.validated_data
        return Response(
            archive_scenarios(
                job,
                body["scenario_keys"],
                reason=body.get("reason") or "",
                user=request.user,
            )
        )

    @validated_request(
        query_serializer=HarnessScenarioRunsQuerySerializer,
        responses={200: HarnessScenarioRunsResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_scenario_runs",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"scenarios/(?P<key>[^/]{1,255})/runs",
    )
    def scenario_runs(self, request, pk=None, key=None):
        """Bounded per-run trial outcomes for one scenario, newest first."""
        from simulate.selectors.harness_scenario_runs import scenario_run_history

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        # A coding agent's held-back case reads as one the environment does not have.
        if key in _held_back_from(request, job):
            return Response(
                {"detail": "Scenario not found"}, status=status.HTTP_404_NOT_FOUND
            )
        return Response(
            scenario_run_history(
                job,
                key,
                current_suite_version_id=request.validated_query_data.get(
                    "suite_version_id"
                ),
                limit=request.validated_query_data["limit"],
            )
        )

    @validated_request(
        query_serializer=HarnessHistoryQuerySerializer,
        responses={200: HarnessHistoryResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_scenarios_history",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="scenarios/history",
    )
    def scenarios_history(self, request, pk=None):
        """Chronological history combining suite/environment versions, runs and evidence imports."""
        from simulate.selectors.harness_history import environment_history

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        query = request.validated_query_data
        return Response(
            environment_history(
                job,
                kinds=query.get("kind") or None,
                limit=query["limit"],
                before=query.get("before"),
                before_id=query.get("before_id"),
                versioning_enabled=version_reads.versioning_enabled(),
            )
        )

    @viewer_denied("save environment drafts")
    @validated_request(
        request_serializer=HarnessDraftSaveSerializer,
        responses={200: HarnessDraftSaveResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path=r"drafts/save")
    def save_drafts(self, request, pk=None):
        """Make every named draft, or the validated candidates, live together; returns the new defaults and every
        version."""
        from simulate.services.harness_versioning.candidate_promotion import (
            promote_candidates,
        )
        from simulate.services.harness_versioning.drafts import SaveRequest, save_drafts

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = request.validated_data
        from simulate.services.harness_scenario_actions import not_active

        if "candidates" in body:
            saved = promote_candidates(
                job,
                {name: str(value) for name, value in body["candidates"].items()},
                expected_review_digest=body.get("expected_review_digest"),
                name=body.get("name") or "",
                idempotency_key=body["idempotency_key"],
                user=request.user,
            )
            return Response(_saved(request, saved, not_active(job)))
        saved = save_drafts(
            job,
            {
                one["piece"]: SaveRequest(
                    expected_parent_id=one["expected_parent_id"],
                    expected_revision=one.get("expected_revision"),
                    expected_review_digest=body.get("expected_review_digest"),
                    name=body.get("name") or "",
                )
                for one in body["drafts"]
            },
            idempotency_key=body["idempotency_key"],
            user=request.user,
        )
        # The cases saved as Draft: they do not run until validated.
        return Response(_saved(request, saved, not_active(job)))

    @viewer_denied("discard environment drafts")
    @swagger_auto_schema(
        responses={204: "Discarded"},
        operation_id="simulate_api_harness-environments_discard_draft",
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path=r"drafts/(?P<piece>environment|suite)",
    )
    def discard_draft(self, request, pk=None, piece=None):
        """Set one piece's unsaved changes aside; discarding none is not an error."""
        from simulate.services.harness_versioning.drafts import discard_draft

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        discard_draft(job, piece, user=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(
        responses={200: DesignReviewSerializer},
        operation_id="simulate_api_harness-environments_design_review",
    )
    @action(detail=True, methods=["get"], url_path="design-review")
    def design_review(self, request, pk=None):
        from simulate.services.harness_design_review import design_document

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(design_document(job))

    @viewer_denied("change the environment's design")
    @validated_request(
        request_serializer=DesignEditRequestSerializer,
        responses={200: DesignReviewSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_design_review_edit",
    )
    @action(detail=True, methods=["post"], url_path="design-review/edits")
    def add_design_edit(self, request, pk=None):
        from simulate.services.harness_design_review import add_edit, design_document

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = request.validated_data
        job = add_edit(
            job,
            op=body["op"],
            kind=body["kind"],
            item_id=body.get("id") or "",
            text=body.get("text"),
            user=request.user,
        )
        return Response(design_document(job))

    @viewer_denied("change the environment's design")
    @swagger_auto_schema(
        responses={200: DesignReviewSerializer},
        operation_id="simulate_api_harness-environments_design_review_undo",
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path=r"design-review/edits/(?P<edit_id>[0-9a-f]{32})",
    )
    def undo_design_edit(self, request, pk=None, edit_id=None):
        from simulate.services.harness_design_review import design_document, undo_edit

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        job = undo_edit(job, edit_id, user=request.user)
        return Response(design_document(job))

    @validated_request(
        query_serializer=DesignImpactQuerySerializer,
        responses={200: DesignImpactSerializer},
        operation_id="simulate_api_harness-environments_design_review_impact",
    )
    @action(detail=True, methods=["get"], url_path="design-review/impact")
    def design_impact(self, request, pk=None):
        from simulate.services.harness_design_review import impact

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        query = request.validated_query_data
        return Response(impact(job, query["kind"], query["id"]))

    @viewer_denied("approve the environment's design")
    @validated_request(
        request_serializer=DesignApproveRequestSerializer,
        responses={200: DesignReviewSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_design_review_approve",
    )
    @action(detail=True, methods=["post"], url_path="design-review/approve")
    def approve_design(self, request, pk=None):
        from simulate.services.harness_design_review import approve, design_document
        from simulate.services.hosted_harness_ingress import _public_base_url

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        job = approve(
            job,
            user=request.user,
            base_url=_public_base_url(request),
            revision=request.validated_data["revision"],
            sources=request.validated_data.get("sources"),
            request=request,
        )
        return Response(design_document(job))

    @viewer_denied("change the environment's sources")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: DesignSourcesSerializer},
        operation_id="simulate_api_harness-environments_design_review_sources_retry",
    )
    @action(detail=True, methods=["post"], url_path="design-review/sources/retry")
    def retry_design_sources(self, request, pk=None):
        from simulate.services.harness_design_review_sources import retry_sources

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response({"source_review_id": retry_sources(request, job)})

    @viewer_denied("change the environment's sources")
    @validated_request(
        request_serializer=DesignSourceRemoveRequestSerializer,
        responses={200: DesignSourcesSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_design_review_sources_remove",
    )
    @action(detail=True, methods=["post"], url_path="design-review/sources/remove")
    def remove_design_source(self, request, pk=None):
        from simulate.services.harness_design_review_sources import remove_source

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(
            {
                "source_review_id": remove_source(
                    request, job, request.validated_data["key"]
                )
            }
        )

    @viewer_denied("start the build again")
    @validated_request(
        request_serializer=HarnessEnvironmentBuildRetryRequestSerializer,
        responses={202: HarnessEnvironmentBuildRetrySerializer},
        operation_id="simulate_api_harness-environments_build_retry",
        operation_description=(
            "Start a stopped build again from the last completed step (or from the "
            "beginning when start_over=true). A build with a saved checkpoint resumes "
            "at world, scenarios, validation, or checks rather than restarting from step 1."
        ),
    )
    @action(detail=True, methods=["post"], url_path="build/retry")
    def retry_build(self, request, pk=None):
        from simulate.services.harness_build_retry import retry_failed_build
        from simulate.services.hosted_harness_ingress import _public_base_url

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        job, resume_from = retry_failed_build(
            job,
            user=request.user,
            base_url=_public_base_url(request),
            request=request,
            start_over=request.validated_data["start_over"],
        )
        return Response(
            {
                "environment_id": str(job.id),
                "state": job.state,
                "resume_from": resume_from,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @viewer_denied("resume the build")
    @validated_request(
        request_serializer=HarnessEnvironmentBuildResumeRequestSerializer,
        responses={202: HarnessEnvironmentBuildResumeResponseSerializer},
        operation_id="simulate_api_harness-environments_build_resume",
        operation_description=(
            "Validate supplied missing inputs (including live credential probes), "
            "create a new AgentVersion when agent credentials or config change, and "
            "resume a paused or stopped build from the exact stopped stage."
        ),
    )
    @action(detail=True, methods=["post"], url_path="build/resume")
    def resume_build(self, request, pk=None):
        from simulate.services.harness_build_retry import resume_build_with_inputs
        from simulate.services.hosted_harness_ingress import _public_base_url

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        job, resume_from, applied = resume_build_with_inputs(
            job,
            inputs=request.validated_data,
            user=request.user,
            base_url=_public_base_url(request),
            request=request,
            start_over=request.validated_data["start_over"],
        )
        return Response(
            {
                "environment_id": str(job.id),
                "state": job.state,
                "resume_from": resume_from,
                "new_agent_version_id": applied.new_agent_version_id,
                "new_agent_version_number": applied.new_agent_version_number,
                "probes": applied.probes,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @viewer_denied("discard the environment's design")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: DesignReviewSerializer},
        operation_id="simulate_api_harness-environments_design_review_discard",
    )
    @action(detail=True, methods=["post"], url_path="design-review/discard")
    def discard_design(self, request, pk=None):
        from simulate.services.harness_design_review import design_document, discard

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        return Response(design_document(discard(job, user=request.user)))

    @validated_request(
        responses={200: ScratchDesignEditsSerializer},
        operation_id="simulate_api_harness-environments_design_edits",
    )
    @action(detail=True, methods=["get"], url_path="design-edits")
    def design_edits(self, request, pk=None):
        from simulate.services.harness_design_edits import edits_document

        job = self._job(request, pk, designs=True)
        if job is None:
            return self._not_found()
        return Response(edits_document(job))

    @viewer_denied("change the environment's design")
    @validated_request(
        request_serializer=ScratchDesignEditRequestSerializer,
        responses={200: ScratchDesignEditsSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_design_edits_add",
    )
    @action(detail=True, methods=["post"], url_path="design-edits/edits")
    def add_scratch_design_edit(self, request, pk=None):
        from simulate.services.harness_design_edits import add_edit, edits_document

        job = self._job(request, pk, designs=True)
        if job is None:
            return self._not_found()
        body = request.validated_data
        job = add_edit(
            job,
            op=body["op"],
            section=body["section"],
            index=body["index"],
            text=body.get("text"),
            user=request.user,
        )
        return Response(edits_document(job))

    @viewer_denied("change the environment's design")
    @swagger_auto_schema(
        responses={200: ScratchDesignEditsSerializer},
        operation_id="simulate_api_harness-environments_design_edits_undo",
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path=r"design-edits/edits/(?P<edit_id>[0-9a-f]{32})",
    )
    def undo_scratch_design_edit(self, request, pk=None, edit_id=None):
        from simulate.services.harness_design_edits import edits_document, undo_edit

        job = self._job(request, pk, designs=True)
        if job is None:
            return self._not_found()
        job = undo_edit(job, edit_id, user=request.user)
        return Response(edits_document(job))

    @validated_request(
        query_serializer=ScratchDesignImpactQuerySerializer,
        responses={200: ScratchDesignImpactSerializer},
        operation_id="simulate_api_harness-environments_design_edits_impact",
    )
    @action(detail=True, methods=["get"], url_path="design-edits/impact")
    def scratch_design_impact(self, request, pk=None):
        from simulate.services.harness_design_edits import impact

        job = self._job(request, pk, designs=True)
        if job is None:
            return self._not_found()
        query = request.validated_query_data
        return Response(impact(job, query["section"], query["index"]))

    @viewer_denied("approve the environment's design")
    @validated_request(
        request_serializer=ScratchDesignApproveRequestSerializer,
        responses={200: ScratchDesignEditsSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_design_edits_approve",
    )
    @action(detail=True, methods=["post"], url_path="design-edits/approve")
    def approve_scratch_design(self, request, pk=None):
        from simulate.services.harness_design_edits import approve, edits_document
        from simulate.services.hosted_harness_ingress import _public_base_url

        job = self._job(request, pk, designs=True)
        if job is None:
            return self._not_found()
        job = approve(
            job,
            user=request.user,
            revision=request.validated_data["revision"],
            base_url=_public_base_url(request),
        )
        return Response(edits_document(job))

    @validated_request(
        request_serializer=EvidenceImportCreateSerializer,
        responses={201: EvidenceImportSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_evidence_imports",
    )
    @action(detail=True, methods=["post"], url_path="evidence-imports")
    def evidence_imports(self, request, pk=None):
        """Freeze Observe sessions or calls or dataset rows, or store transcripts
        a person added, as evidence for this environment's tests; returns what
        each holds and lacks, and what redaction replaces. Nothing is drafted or
        run."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        restricted = coding_agent_reader(request) is not None
        if restricted:
            # Its cases must join the cases shown to it (import_readable), which
            # needs a suite version: refused before anything is imported or marked.
            preview_required_held_back(job)
        traces = SessionTraces(job.id)
        # Resolve Observe session-trace ties before creating the import (outside
        # its environment row lock): if Observe cannot answer, refuse with 503
        # storing and marking nothing, and never keep the row lock open through
        # import_readable.
        evidence_import, evidence = self._created_import(
            request, job, preload_traces=traces if restricted else None
        )
        return Response(
            _shown_import(
                request, _bundle(request, job, evidence_import, evidence, traces=traces)
            ),
            status=status.HTTP_201_CREATED,
        )

    def _created_import(
        self, request, job, *, preload_traces: SessionTraces | None = None
    ) -> tuple[EvidenceImport, dict | None]:
        """The import a create asks for, with the evidence it was made from when it
        read any (None for transcripts, which are stored)."""
        body = request.validated_data
        settings = ImportSettings(
            goal=body["goal"],
            starting_data=body["starting_data"],
            suite=body["suite"],
            tags=body["tags"],
        )
        if body["source_kind"] == EvidenceImport.SourceKind.TRANSCRIPT:
            if preload_traces is not None:
                preload_traces.preload()
            evidence_import = create_transcript_import(
                environment=job,
                transcripts=[
                    TranscriptInput(one["name"], one["format"], one["text"])
                    for one in body["transcripts"]
                ],
                production=body.get("production", False),
                user=request.user,
                settings=settings,
            )
            return evidence_import, None
        if body["source_kind"] == EvidenceImport.SourceKind.DATASET:
            # The datasets the caller may read, scoped as Observe's projects are.
            datasets = Dataset.no_workspace_objects.filter(
                project_workspace_scope_q(request, project_prefix=""), deleted=False
            )
            dataset = evidence_dataset(datasets, job, body["dataset_id"])
            if dataset is None:
                raise NotFound("Dataset not found in this environment's workspace")
            if preload_traces is not None:
                preload_traces.preload()
            return create_dataset_import(
                environment=job,
                dataset=dataset,
                columns=body["columns"],
                row_ids=[str(row_id) for row_id in body.get("ids") or []],
                production=body.get("production", False),
                all_rows=body["selected_all_rows"],
                user=request.user,
                settings=settings,
            )
        if body["source_kind"] == EvidenceImport.SourceKind.FAILING_CASE:
            run_job = (
                user_environment_runs(job)
                .filter(
                    test_execution_id=body["run_id"],
                    state=HostedHarnessJob.State.COMPLETED,
                    test_execution__run_test__organization_id=job.organization_id,
                    test_execution__run_test__deleted=False,
                    deleted=False,
                )
                .select_related("test_execution", "test_execution__run_test")
                .first()
            )
            run = run_job.test_execution if run_job is not None else None
            if run is None:
                raise NotFound("Run not found in this environment")
            readable = previewed_readable(request, job)
            if readable is not None:
                # Answered as a key that names no failing case, so it says nothing more.
                asked = dict.fromkeys(key.strip() for key in body["scenario_keys"])
                unread = [key for key in asked if key and key not in readable]
                if unread:
                    raise cases_not_failing(unread)
            if preload_traces is not None:
                preload_traces.preload()
            return create_failing_case_import(
                environment=job,
                run=run,
                scenario_keys=body["scenario_keys"],
                user=request.user,
                variations_per_case=body.get("variations_per_case", 3),
                reproduce=body.get("reproduce", True),
                settings=settings,
            )
        if body["source_kind"] == EvidenceImport.SourceKind.ERROR_FEED:
            check_ee_feature(EEFeature.ERROR_FEED, org_id=str(job.organization_id))
            project = evidence_project(
                project_queryset_for_request(request), job, body["project_id"]
            )
            if project is None:
                raise NotFound("Project not found in this environment's workspace")
            picks = [
                ErrorFeedPick(
                    cluster_id=one["cluster_id"],
                    source_id=one["source_id"],
                    unit=one.get("unit", "trace"),
                )
                for one in body["picks"]
            ]
            if preload_traces is not None:
                session_unit = EvidenceImport.SourceKind.SESSION.value
                preload_traces.preload(
                    project_id=project.id,
                    sessions=[
                        pick.source_id for pick in picks if pick.unit == session_unit
                    ],
                    traces=[
                        pick.source_id for pick in picks if pick.unit != session_unit
                    ],
                )
            return create_error_feed_import(
                environment=job,
                project=project,
                picks=picks,
                user=request.user,
                reproduce=body.get("reproduce", True),
                settings=settings,
            )
        project = evidence_project(
            project_queryset_for_request(request), job, body["project_id"]
        )
        if project is None:
            raise NotFound("Project not found in this environment's workspace")
        selection = body.get("selection")
        source_ids = (
            selected_sources(
                project,
                body["source_kind"],
                selection,
                user=request.user,
                workspace=getattr(request, "workspace", None),
            )
            if selection is not None
            else [str(source_id) for source_id in body["ids"]]
        )
        if preload_traces is not None:
            is_session = body["source_kind"] == EvidenceImport.SourceKind.SESSION
            preload_traces.preload(
                project_id=project.id,
                sessions=source_ids if is_session else (),
                traces=() if is_session else source_ids,
            )
        return create_evidence_import(
            environment=job,
            project=project,
            source_kind=body["source_kind"],
            source_ids=source_ids,
            user=request.user,
            settings=settings,
            selection=self._selection_with_topic(project, selection, body.get("topic")),
        )

    @staticmethod
    def _selection_with_topic(project, selection: dict | None, source) -> dict | None:
        """The selection an Observe import keeps, with the topic of the project
        its sources were picked from, if the request names one: the topic's page
        finds the import by it (tracer.services.topics.loop). A topic that is
        gone meanwhile is left out; the sources are imported all the same."""
        from tracer.services.topics.loop import (
            TOPIC_KEY,
            TOPIC_SOURCES,
            open_topic,
            topic_reference,
        )

        topic = open_topic(project, source["topic_id"]) if source else None
        if topic is None:
            return selection
        reference = topic_reference(topic, filters=source["filters"])
        if "source_ids" in source:
            # Others were picked beside the topic's: its page counts its own.
            reference[TOPIC_SOURCES] = [str(one) for one in source["source_ids"]]
        return {**(selection or {}), TOPIC_KEY: reference}

    @validated_request(
        responses={200: EvidenceImportListItemSerializer(many=True)},
        request_methods=["GET"],
        operation_id="simulate_api_harness-environments_list_evidence_imports",
    )
    @evidence_imports.mapping.get
    def list_evidence_imports(self, request, pk=None):
        """This environment's imports a person can still finish, newest first.
        Read from what each import stores: no source is read again."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        traces = SessionTraces(job.id)
        # Listed before any case is marked as read (read_then_mark): a list refused
        # because Observe cannot say which session a trace is in marks nothing.
        listed = read_then_mark(
            request,
            job,
            lambda readable: open_evidence_imports(
                job, readable=readable, traces=traces
            ),
        )
        return Response(EvidenceImportListItemSerializer(listed, many=True).data)

    @validated_request(
        responses={200: EvidenceImportSerializer},
        operation_id="simulate_api_harness-environments_evidence_import",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})",
    )
    def evidence_import(self, request, pk=None, import_id=None):
        """One evidence import, read from Observe again: a source deleted since
        reads as unavailable, and a changed one says so."""
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        evidence_import = environment_evidence_import(job, identifier)
        if evidence_import is None:
            raise NotFound("Evidence import not found")
        return Response(_shown_import(request, _bundle(request, job, evidence_import)))

    @swagger_auto_schema(
        responses={204: "Discarded"},
        operation_id="simulate_api_harness-environments_discard_evidence_import",
    )
    @evidence_import.mapping.delete
    def discard_import(self, request, pk=None, import_id=None):
        """Discard an import never added, and a transcript's stored text with it.
        Of an import with added cases, only the cases not added are discarded."""
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        evidence_import = _editable_import(job, identifier)
        discard_evidence_import(evidence_import)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(
        request_serializer=EvidenceImportDraftSerializer,
        responses={202: EvidenceImportReviewSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})/draft",
    )
    def draft_evidence_cases(self, request, pk=None, import_id=None):
        """Queue an import's waiting cases for the environment's builder, which
        drafts them DRAFT_BATCH at a time, one batch after another. Each turn runs
        in a chat of the import's own; nothing it does reaches the environment
        until a person adds the drafted cases."""
        version_reads.require_versioning()
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        evidence_import = _editable_import(job, identifier)
        if coding_agent_reader(request) is not None:
            # The cases it drafts join the cases shown to it (import_readable), which
            # needs a suite version: refused before any drafting starts.
            preview_required_held_back(job)
        traces = _asked(request, job, evidence_import)
        body = request.validated_data
        start_drafting(
            evidence_import,
            None if body["all_pending"] else [str(one) for one in body["case_ids"]],
            user=request.user,
            shows=body["shows"],
        )
        return self._review(
            request, job, identifier, status.HTTP_202_ACCEPTED, traces=traces
        )

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={202: EvidenceImportReviewSerializer},
        operation_id="simulate_api_harness-environments_stop_evidence_drafting",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})/draft/stop",
    )
    def stop_evidence_drafting(self, request, pk=None, import_id=None):
        """Stop drafting between batches: the batch drafting now finishes and keeps
        its drafts, and no further batch starts. Asking again changes nothing."""
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        evidence_import = _editable_import(job, identifier)
        # Stopped first, unlike the other writes (_asked): a stop reads nothing of
        # Observe and must take effect while Observe cannot answer. Only the reply
        # is then refused (503), and its read marks nothing; asking again is safe.
        stop_batches(evidence_import)
        return self._review(request, job, identifier, status.HTTP_202_ACCEPTED)

    @staticmethod
    def _parse_non_negative_int(raw: str | None, name: str) -> int | None:
        if raw is None or raw == "":
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                {name: f"{name} must be a non-negative integer"}
            ) from exc
        if value < 0:
            raise ValidationError({name: f"{name} must be a non-negative integer"})
        return value

    def _review(
        self,
        request,
        job,
        identifier,
        code=status.HTTP_200_OK,
        *,
        traces=None,
        cases_offset: int = 0,
        cases_limit: int | None = None,
    ) -> Response:
        """An import's review as its caller reads it: a coding agent's leaves out the
        cases its environment holds back from it, and keeps the ones it reads shown
        before the answer is sent (import_readable). ``traces``: what Observe said
        before the call stored anything (_asked)."""
        evidence_import = review_import(job, identifier)
        if evidence_import is None:
            raise NotFound("Evidence import not found")
        if traces is None:
            traces = SessionTraces(job.id)
        epoch_blocker = import_epoch_blocker(evidence_import)
        readable = import_readable(request, job, evidence_import, traces=traces)
        return Response(
            EvidenceImportReviewSerializer(
                import_review(
                    evidence_import,
                    epoch_blocker=epoch_blocker,
                    readable=readable,
                    traces=traces,
                    cases_offset=cases_offset,
                    cases_limit=cases_limit,
                )
            ).data,
            status=code,
        )

    @validated_request(
        responses={200: EvidenceImportReviewSerializer},
        operation_id="simulate_api_harness-environments_evidence_import_review",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})/review",
    )
    def evidence_import_review(self, request, pk=None, import_id=None):
        """An import as its review and its drafting progress read it: from the
        database only, with no source read, so it can be asked every few seconds."""
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        cases_offset = self._parse_non_negative_int(
            request.query_params.get("cases_offset"), "cases_offset"
        )
        cases_limit = self._parse_non_negative_int(
            request.query_params.get("cases_limit"), "cases_limit"
        )
        return self._review(
            request,
            job,
            identifier,
            cases_offset=0 if cases_offset is None else cases_offset,
            cases_limit=cases_limit,
        )

    @validated_request(
        responses={200: EvidenceImportCaseDetailSerializer},
        operation_id="simulate_api_harness-environments_evidence_import_case",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=(
            r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})"
            r"/cases/(?P<case_id>[0-9a-fA-F-]{36})"
        ),
    )
    def evidence_import_case(self, request, pk=None, import_id=None, case_id=None):
        """One case of an import with its source read now, redacted, and the
        scenario the builder drafted for it."""
        job = self._job(request, pk)
        identifier, case_identifier = _uuid_or_none(import_id), _uuid_or_none(case_id)
        if job is None or identifier is None or case_identifier is None:
            return self._not_found()
        evidence_import = environment_evidence_import(job, identifier)
        case = (
            evidence_import.cases.filter(id=case_identifier).first()
            if evidence_import is not None
            else None
        )
        if evidence_import is None or case is None:
            raise NotFound("Evidence case not found")
        # A coding agent reads no case its environment holds back from it, as in
        # evidence_import.
        traces = SessionTraces(job.id)
        readable = import_readable(request, job, evidence_import, traces=traces)
        if not readable_import_cases(evidence_import, [case], readable, traces=traces):
            raise NotFound("Evidence case not found")
        return Response(
            EvidenceImportCaseDetailSerializer(
                case_detail(job, evidence_import, case)
            ).data
        )

    @validated_request(
        request_serializer=EvidenceImportRejectSerializer,
        responses={200: EvidenceImportReviewSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_reject_evidence_cases",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})/reject",
    )
    def reject_evidence_cases(self, request, pk=None, import_id=None):
        """Reject drafted or blocked cases, keeping the person's reason on each."""
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        body = request.validated_data
        evidence_import = _editable_import(job, identifier)
        traces = _asked(request, job, evidence_import)
        reject_cases(
            evidence_import,
            [str(one) for one in body["case_ids"]],
            reason=body["reason"],
        )
        return self._review(request, job, identifier, traces=traces)

    @validated_request(
        request_serializer=EvidenceCaseIdsSerializer,
        responses={
            200: EvidenceImportReviewSerializer,
            409: EvidenceImportRefusalSerializer,
        },
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_unreject_evidence_cases",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})/unreject",
    )
    def unreject_evidence_cases(self, request, pk=None, import_id=None):
        """Restore rejected cases back to drafted (or blocked), all of them or none.
        When a rejection made another import's copy of any of the cases the one to
        draft, nothing is restored and the answer is 409 ``case_copy_promoted``."""
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        body = request.validated_data
        evidence_import = _editable_import(job, identifier)
        traces = _asked(request, job, evidence_import)
        unreject_cases(
            evidence_import,
            [str(one) for one in body["case_ids"]],
        )
        return self._review(request, job, identifier, traces=traces)

    @validated_request(
        request_serializer=EvidenceImportMergeSerializer,
        responses={200: EvidenceImportReviewSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_merge_evidence_cases",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})/merge",
    )
    def merge_evidence_cases(self, request, pk=None, import_id=None):
        """Merge drafted cases into one: the kept case carries every merged
        source as its provenance once it is added."""
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        body = request.validated_data
        evidence_import = _editable_import(job, identifier)
        traces = _asked(request, job, evidence_import)
        merge_cases(
            evidence_import,
            [str(one) for one in body["case_ids"]],
            keep=str(body["keep"]),
        )
        return self._review(request, job, identifier, traces=traces)

    @validated_request(
        request_serializer=EvidenceImportRunEpochSerializer,
        responses={200: EvidenceImportReviewSerializer},
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
        operation_id="simulate_api_harness-environments_run_evidence_epoch",
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})/run-epoch",
    )
    def run_evidence_epoch(self, request, pk=None, import_id=None):
        """Run Epoch from the review: add the kept drafts, discard every other
        case, run the current version on the kept scenarios, and start the epoch
        from that run once it finishes."""

        version_reads.require_versioning()
        # Run Epoch is the Epoch feature, gated by plan as its own routes gate it.
        organization = request_organization(request)
        if organization is None:
            return self._not_found()
        check_ee_feature(EEFeature.FIX_MY_AGENT, org_id=str(organization.id))
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        body = dict(request.validated_data)
        case_ids = [str(one) for one in body.pop("case_ids")]
        if body.pop("notify_me", False):
            body["notify_user_ids"] = [str(request.user.id)]
        evidence_import = _editable_import(job, identifier)
        launch = IssueLaunch.model_validate(body)
        traces = _asked(request, job, evidence_import)
        run_import_epoch(
            evidence_import, case_ids=case_ids, launch=launch, user=request.user
        )
        return self._review(request, job, identifier, traces=traces)

    @validated_request(
        query_serializer=EvidencePeekQuerySerializer,
        responses={200: EvidencePeekSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_peek_evidence_source",
    )
    @action(detail=True, methods=["get"], url_path="evidence-sources/peek")
    def peek_evidence_source(self, request, pk=None):
        """One Observe session, trace or call of the environment's agent's linked
        project at a glance, redacted as an import redacts it."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        query = request.validated_query_data
        project = evidence_project(
            project_queryset_for_request(request), job, query["project_id"]
        )
        if project is None or not is_agent_project(job, project):
            raise NotFound("Project not found for this environment's agent")
        found = peek(project, query["kind"], query["id"])
        if found is None:
            raise NotFound("Source not found in the project")
        return Response(EvidencePeekSerializer(found).data)

    @validated_request(
        query_serializer=ErrorFeedIssuesQuerySerializer,
        responses={200: ErrorFeedIssuesResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_error_feed_evidence_sources",
    )
    @action(detail=True, methods=["get"], url_path="evidence-sources/error-feed")
    def error_feed_evidence_sources(self, request, pk=None):
        """Open Error Feed issues on the environment's agent's linked Observe project."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        check_ee_feature(EEFeature.ERROR_FEED, org_id=str(job.organization_id))
        query = request.validated_query_data
        link = agent_observe_project(job)
        if link.project is None:
            return Response(
                ErrorFeedIssuesResponseSerializer(
                    {
                        "linked": False,
                        "project": None,
                        "total": 0,
                        "limit": query["limit"],
                        "offset": query["offset"],
                        "items": [],
                    }
                ).data
            )
        # Ensure caller may access the linked Observe project.
        project = evidence_project(
            project_queryset_for_request(request), job, link.project.id
        )
        if project is None:
            return Response(
                ErrorFeedIssuesResponseSerializer(
                    {
                        "linked": False,
                        "project": None,
                        "total": 0,
                        "limit": query["limit"],
                        "offset": query["offset"],
                        "items": [],
                    }
                ).data
            )
        data = error_feed_issues(
            job,
            project=project,
            search=query.get("search") or None,
            severity=query.get("severity") or None,
            status=query.get("status") or "open",
            limit=query["limit"],
            offset=query["offset"],
        )
        return Response(
            ErrorFeedIssuesResponseSerializer({"linked": True, **data}).data
        )

    @validated_request(
        query_serializer=ErrorFeedSituationsQuerySerializer,
        responses={200: ErrorFeedSituationsResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_error_feed_issue_situations",
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="evidence-sources/error-feed/situations",
    )
    def error_feed_issue_situations(self, request, pk=None):
        """Expand one Error Feed issue into distinct failing situations (0 LLM calls)."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        check_ee_feature(EEFeature.ERROR_FEED, org_id=str(job.organization_id))
        link = agent_observe_project(job)
        if link.project is None:
            raise NotFound("No linked Observe project for this environment's agent")
        project = evidence_project(
            project_queryset_for_request(request), job, link.project.id
        )
        if project is None:
            raise NotFound("Project not found in this environment's workspace")
        found = issue_situations(
            job, project, request.validated_query_data["cluster_id"]
        )
        if found is None:
            raise NotFound("Error Feed issue not found in this project")
        return Response(ErrorFeedSituationsResponseSerializer(found).data)

    @validated_request(
        query_serializer=FailingCasesQuerySerializer,
        responses={200: FailingCasesResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_failing_case_evidence_sources",
    )
    @action(detail=True, methods=["get"], url_path="evidence-sources/failing-cases")
    def failing_case_evidence_sources(self, request, pk=None):
        """Completed runs and failing/flaky cases of this environment for variation generation."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        query = request.validated_query_data
        data = failing_cases_picker(
            job,
            run_id=query.get("run_id"),
            limit=query["limit"],
        )
        return Response(FailingCasesResponseSerializer(data).data)

    @validated_request(
        query_serializer=ImportedSourcesQuerySerializer,
        responses={200: ImportedSourcesResponseSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_imported_evidence_sources",
    )
    @action(detail=True, methods=["get"], url_path="evidence-sources/imported")
    def imported_evidence_sources(self, request, pk=None):
        """Which Observe source IDs, or rows of a dataset, are already added or
        drafted in this environment."""
        job = self._job(request, pk)
        query = request.validated_query_data
        if "dataset_id" in query:
            return self._imported_dataset_rows(request, job, query["dataset_id"])
        if job is None:
            return self._not_found()
        project = evidence_project(
            project_queryset_for_request(request), job, query["project_id"]
        )
        if project is None:
            raise NotFound("Project not found in this environment's workspace")
        raw_ids = [
            one.strip() for one in (query.get("ids") or "").split(",") if one.strip()
        ]
        return Response(
            ImportedSourcesResponseSerializer(
                {
                    "statuses": imported_observe_sources(
                        job, project, raw_ids[:MAX_IMPORTED_IDS]
                    ),
                    "truncated": len(raw_ids) > MAX_IMPORTED_IDS,
                    "limit": MAX_IMPORTED_IDS,
                }
            ).data
        )

    def _imported_dataset_rows(self, request, job, dataset_id) -> Response:
        """The rows of a dataset already added or drafted in ``job``. The
        environment and the dataset are each found in the caller's organization
        and workspace before any case is read, and either one missing is the same
        404: it never says which of the two exists."""
        dataset: Dataset | None = None
        if job is not None:
            # The datasets the caller may read, scoped as Observe's projects are.
            datasets = Dataset.no_workspace_objects.filter(
                project_workspace_scope_q(request, project_prefix=""), deleted=False
            )
            dataset = evidence_dataset(datasets, job, dataset_id)
        if job is None or dataset is None:
            return Response(
                build_error_envelope(
                    IMPORTED_ROWS_NOT_FOUND, status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            ImportedSourcesResponseSerializer(imported_dataset_rows(job, dataset)).data
        )

    @validated_request(
        request_serializer=EvidenceImportAddSerializer,
        responses={200: EvidenceImportAddResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"evidence-imports/(?P<import_id>[0-9a-fA-F-]{36})/add",
    )
    def add_evidence_cases(self, request, pk=None, import_id=None):
        """Add an import's drafted cases to the suite: saved with them when the
        review saw no unsaved changes, else beside those changes in the draft."""
        from simulate.services.harness_versioning.drafts import DraftRef

        version_reads.require_versioning()
        job = self._job(request, pk)
        identifier = _uuid_or_none(import_id)
        if job is None or identifier is None:
            return self._not_found()
        evidence_import = _editable_import(job, identifier)
        traces = _asked(request, job, evidence_import)
        body = request.validated_data
        saved = add_to_suite(
            evidence_import,
            [str(case_id) for case_id in body["case_ids"]],
            expected={
                piece: DraftRef(str(ref["id"]) if ref["id"] else None, ref["revision"])
                for piece, ref in body["expected_drafts"].items()
            },
            idempotency_key=body["idempotency_key"],
            user=request.user,
        )
        evidence_import = environment_evidence_import(job, identifier)
        if evidence_import is None:
            raise NotFound("Evidence import not found")
        data = EvidenceImportAddResponseSerializer(
            {
                "saved": saved,
                "evidence_import": _bundle(
                    request, job, evidence_import, traces=traces
                ),
            }
        ).data
        if epoch_agent_answers.from_agent(request):
            data["evidence_import"] = epoch_agent_answers.evidence_import(
                data["evidence_import"]
            )
        return Response(data)

    @validated_request(
        query_serializer=HarnessNudgeListQuerySerializer,
        responses={200: HarnessNudgeSerializer(many=True)},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["get"], url_path="nudges")
    def nudges(self, request, pk=None):
        """This environment's offers to rebuild after a change, newest first."""
        from simulate.services.harness_versioning.nudges import list_nudges

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        states = request.validated_query_data.get("state")
        return Response(list_nudges(job, states=states))

    @viewer_denied("answer a rebuild prompt")
    @validated_request(
        request_serializer=HarnessNudgeAnswerSerializer,
        responses={200: HarnessNudgeSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"nudges/(?P<nudge_id>[0-9a-fA-F-]{36})/answer",
    )
    def answer_nudge(self, request, pk=None, nudge_id=None):
        """Skip ("no") or Rebuild ("yes") a pending nudge; returns the nudge."""
        from simulate.services.harness_versioning.nudges import (
            answer_nudge,
            nudge_not_found,
        )

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        identifier = _uuid_or_none(nudge_id)
        if identifier is None:
            raise nudge_not_found()
        return Response(
            answer_nudge(
                job,
                identifier,
                answer=request.validated_data["answer"],
                user=request.user,
                request=request,
            )
        )

    @viewer_denied("dismiss a rebuild prompt")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: HarnessNudgeSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"nudges/(?P<nudge_id>[0-9a-fA-F-]{36})/stop",
    )
    def stop_nudge(self, request, pk=None, nudge_id=None):
        """Stop a queued or running rebuild; it can be run again. Returns the nudge."""
        from simulate.services.harness_versioning.nudges import (
            _nudges,
            nudge_item,
            nudge_not_found,
        )
        from simulate.services.harness_versioning.rebuild import stop_rebuild

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        identifier = _uuid_or_none(nudge_id)
        if identifier is None:
            raise nudge_not_found()
        nudge = stop_rebuild(job, identifier, user=request.user)
        return Response(nudge_item(_nudges(job).get(id=nudge.id)))

    @validated_request(
        query_serializer=HarnessCapabilitySelectionQuerySerializer,
        responses={200: HarnessCapabilitySelectionReportSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_capabilities",
    )
    @action(detail=True, methods=["get"], url_path="capabilities")
    def capabilities(self, request, pk=None):
        """The run readiness of an agent, environment and suite pairing, computed now,
        and the selected cases it holds back; an absent id is the environment's default
        and absent keys select the whole suite. No writes."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        query = dict(request.validated_query_data)
        keys = query.pop("keys", None)
        exclude = query.pop("exclude_keys", None)
        trials = query.pop("trials")
        return Response(
            _selection_report(
                request,
                job,
                query,
                keys=keys,
                exclude=exclude,
                trials=trials,
            )
        )

    @validated_request(
        request_serializer=HarnessCapabilitySelectionSerializer,
        responses={200: HarnessCapabilitySelectionReportSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_select_capabilities",
    )
    @capabilities.mapping.post
    def select_capabilities(self, request, pk=None):
        """The same report for a selection too large for a query string. No writes."""
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = dict(request.validated_data)
        keys = body.pop("scenario_ids", None)
        exclude = body.pop("exclude_scenario_ids", None)
        trials = body.pop("trials")
        return Response(
            _selection_report(
                request,
                job,
                body,
                keys=keys,
                exclude=exclude,
                trials=trials,
            )
        )

    # Only this POST carries read filters; other environment actions still require writes.
    select_capabilities._read_query_post = True

    @validated_request(
        query_serializer=HarnessCapabilityHistoryQuerySerializer,
        responses={200: HarnessCertifiedPairingPageSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_capability_history",
    )
    @action(detail=True, methods=["get"], url_path="capabilities/history")
    def capability_history(self, request, pk=None):
        """The pairings certified on this environment, newest first, with the exact
        agent, environment and suite versions of each. No writes."""
        from simulate.services.harness_readiness.release import certified_pairings

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        cursor = request.validated_query_data.get("cursor")
        return Response(certified_pairings(job, cursor=cursor))

    @validated_request(
        query_serializer=HarnessCapabilityCasesQuerySerializer,
        responses={200: HarnessCapabilityCasePageSerializer},
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_capability_cases",
    )
    @action(detail=True, methods=["get"], url_path="capabilities/cases")
    def capability_cases(self, request, pk=None):
        """One page, by scenario number, of the selected cases in a bucket or held
        back by a row. No writes."""
        from simulate.services.harness_readiness import case_page, resolve_pairing

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        query = dict(request.validated_query_data)
        options = {
            name: query.pop(name, None) for name in ("keys", "bucket", "row", "cursor")
        }
        exclude = query.pop("exclude_keys", None)
        trials = query.pop("trials")
        pairing = resolve_pairing(job, **query)
        options["keys"] = _selected_keys(pairing, keys=options["keys"], exclude=exclude)
        return Response(case_page(pairing, trials=trials, **options))

    @validated_request(
        request_serializer=HarnessCapabilityRecheckSerializer,
        responses={202: HarnessCapabilityRecheckResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="capabilities/recheck")
    def recheck_capabilities(self, request, pk=None):
        """Validate a pairing again with a run-less check; moves no default. An absent
        id is the environment's default."""
        from simulate.services.harness_readiness import recheck, resolve_pairing

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        pairing = resolve_pairing(job, **request.validated_data)
        return Response(
            {"validation": recheck(pairing)}, status=status.HTTP_202_ACCEPTED
        )

    @validated_request(
        responses={200: HarnessReadinessFixResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["get"], url_path="capabilities/fix")
    def capability_fix(self, request, pk=None):
        """The environment's latest run readiness fix, or null. No writes."""
        from simulate.services.harness_readiness import fix_runs

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        from simulate.services.harness_readiness.fix_groups import enabled

        # Off, as the readiness rows show no fix either.
        run = fix_runs.latest(job.id) if enabled() else None
        return Response({"fix": fix_runs.serialize(run, job) if run else None})

    @validated_request(
        request_serializer=HarnessReadinessFixStartSerializer,
        responses={202: HarnessReadinessFixResponseSerializer},
        reject_unknown_fields=True,
    )
    @capability_fix.mapping.post
    def start_capability_fix(self, request, pk=None):
        """Fix a group's rows in the builder chat on the current versions, or add
        them to the running fix; a repeated idempotency key returns its run."""
        from simulate.services.harness_readiness import fix_runs

        version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        body = dict(request.validated_data)
        run = fix_runs.start_or_append(
            job,
            group=body.pop("group"),
            rows=body.pop("rows", None),
            idempotency_key=body.pop("idempotency_key"),
            picks=body,
            user=request.user,
        )
        return Response(
            {"fix": fix_runs.serialize(run, job)},
            status=status.HTTP_202_ACCEPTED,
        )

    @validated_request(
        query_serializer=HarnessRunPlanQuerySerializer,
        responses={200: HarnessRunPlanSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["get"], url_path="run-plan")
    def run_plan(self, request, pk=None):
        """The versions a run of these picks would use, what to warn about and whether
        it would start; no writes. An absent pick is the environment's default."""
        from simulate.services.harness_versioning.run_warnings import preview_run
        from simulate.services.hosted_harness import all_run_keys, exclude_from_suite

        query = request.validated_query_data
        picks = VersionPicks(
            agent_version_id=query.get("agent_version_id"),
            environment_version_id=query.get("environment_version_id"),
            suite_version_id=query.get("suite_version_id"),
        )
        if picks.chosen:
            version_reads.require_versioning()
        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        # A coding agent may plan only on the default suite, and never reads its held-back cases.
        refuse_coding_agent_split(request, query.get("split"))
        hidden = _held_back_from(request, job, query.get("suite_version_id"))
        # The keys the run would resolve for the same exclude.
        scenario_keys = exclude_from_suite(
            query.get("exclude_scenario_keys"),
            include=query.get("scenario_keys"),
            split=query.get("split"),
            suite=lambda: all_run_keys(job, picks=picks, hidden=hidden),
        )
        plan = preview_run(
            job,
            picks,
            scenario_keys=scenario_keys,
            hidden=hidden,
            split=query.get("split"),
            trials=query["trials"],
        )
        selected = plan["scenario_keys"] if "scenario_keys" in plan else scenario_keys
        if selected is None:
            selected = all_run_keys(job, picks=picks, hidden=hidden)
        calls = len(selected) * query["trials"]
        plan_payload = {**(job.payload or {}), "scenario_count": calls}
        return Response(
            {
                **plan,
                "trials": query["trials"],
                "calls": calls,
                "max_executions": effective_max_executions_per_run(
                    plan_payload, environment=job
                ),
            }
        )

    @validated_request(
        query_serializer=HarnessCompareRunsQuerySerializer,
        responses={200: HarnessCompareRunsSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["get"], url_path="compare-runs")
    def compare_runs(self, request, pk=None):
        """2-8 finished runs of this environment, scenario version by scenario
        version, with the run detail's search, filters and grouping. The first
        run is the baseline. Not gated on versioning."""
        from django.db.models import Count, Q

        from simulate.selectors.debug_failures import connected_call_counts
        from simulate.selectors.run_cost import run_cost_summaries
        from simulate.selectors.run_resume import resume_states
        from simulate.services.harness_versioning.read import run_version_labels
        from simulate.services.run_compare import run_versions
        from simulate.services.run_compare_page import build_compare_page
        from simulate.views.run_results_v3 import _execution_payload

        job = self._job(request, pk)
        if job is None:
            return self._not_found()
        query = request.validated_query_data
        wanted = query["runs"]
        # A run of this environment is one of its run test's executions.
        found = (
            {
                one.id: one
                for one in comparable_executions()
                .filter(id__in=wanted, run_test_id=job.run_test_id)
                .select_related(
                    "run_test",
                    "agent_definition",
                    "agent_version",
                    "run_test__agent_version",
                    "hosted_harness_job",
                    "hosted_harness_job__fix_run__source_run",
                )
            }
            if job.run_test_id
            else {}
        )
        if len(found) != len(wanted):
            return Response(
                {"detail": "Run not found"}, status=status.HTTP_404_NOT_FOUND
            )
        runs = [found[one] for one in wanted]
        # Only a completed run has graded calls.
        ended = {
            TestExecution.ExecutionStatus.FAILED: "failed",
            TestExecution.ExecutionStatus.CANCELLED: "was cancelled",
        }
        for run in runs:
            if run.status == TestExecution.ExecutionStatus.COMPLETED:
                continue
            details = {"execution_id": str(run.id)}
            if run.status in ended:
                raise HostedHarnessError(
                    f"comparison_run_{run.status}",
                    f"This run {ended[run.status]} before its calls were graded",
                    details=details,
                )
            raise HostedHarnessError(
                "comparison_run_unfinished",
                "Compare this run once it finishes",
                details=details,
            )
        pinned = run_version_labels(wanted, readiness=True)
        page = build_compare_page(runs, query, run_versions(wanted, pinned))
        # The run detail's ordinal: its place among the run test's runs.
        ordinals = (
            user_executions()
            .filter(run_test_id=job.run_test_id)
            .aggregate(
                **{
                    f"run_{index}": Count(
                        "id", filter=Q(created_at__lte=run.created_at)
                    )
                    for index, run in enumerate(runs)
                }
            )
        )
        from simulate.services.sandbox_admission import batch_capacity_queue_summaries

        resumes = resume_states(runs)
        connected = connected_call_counts([run.id for run in runs])
        costs = run_cost_summaries(runs)
        waiting_jobs = {
            run.id: str(run.hosted_harness_job.id)
            for run in runs
            if getattr(run, "hosted_harness_job", None) is not None
            and run.hosted_harness_job.state
            == HostedHarnessJob.State.WAITING_FOR_CAPACITY
        }
        queue_by_job = (
            batch_capacity_queue_summaries(waiting_jobs.values())
            if waiting_jobs
            else {}
        )
        for index, (run, line) in enumerate(zip(runs, page["runs"], strict=True)):
            line["execution"] = {
                **_execution_payload(
                    run,
                    line.pop("execution_summary"),
                    ordinal=ordinals[f"run_{index}"],
                    pinned=pinned.get(str(run.id)) or {},
                    resume=resumes[run.id],
                    connected_calls=connected[str(run.id)],
                    cost=costs[run.id],
                    evals_updated_at=line.pop("evals_updated_at"),
                    capacity_queue=queue_by_job.get(waiting_jobs.get(run.id, "")),
                ),
                **line.pop("scenario_totals"),
            }
        if getattr(request, "mcp_response", False):
            page = compact_comparison(page)
        return Response(page)

    @validated_request(
        query_serializer=HarnessEnvironmentListQuerySerializer,
        responses={200: HarnessEnvironmentListResponseSerializer},
    )
    def list(self, request):
        organization = request_organization(request)
        if organization is None:
            return Response(
                {"detail": "an organization is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        query = request.validated_query_data
        scope = listed_environment_scope(organization, request_workspace(request))
        # Filter and paginate on lightweight ids first so COUNT(*) and page slicing
        # avoid joins, subqueries and JSONB detoasting on non-page rows.
        predicates = EnvironmentStatusPredicates()
        counts, listed_total = listed_status_counts(
            scope.candidates, predicates=predicates
        )
        search = query.get("search")
        filtered = filter_for_list(
            scope.listed,
            predicates=predicates,
            search=search,
            status=query.get("status"),
            agent_type=query.get("agent_type"),
        )
        agent_definition_id = query.get("agent_definition_id")
        unfiltered = (
            not (search or "").strip()
            and not query.get("status")
            and not query.get("agent_type")
            and agent_definition_id is None
            and query.get("project_id") is None
        )
        if agent_definition_id is not None:
            # The agent's own environments, plus tenant-scoped failed/canceled
            # builds linked only via payload.metadata.agent_definition_id.
            filtered = listed_under_any(filtered, [agent_definition_id])
        project_id = query.get("project_id")
        if project_id is not None:
            # Environments of the agents whose production traffic is the project.
            filtered = listed_under_any(filtered, list(linked_agent_ids(project_id)))
        paginator = self.pagination_class()
        if unfiltered:
            paginator.django_paginator_class = _counted_paginator(listed_total)
        page_id_qs: Any = filtered.order_by("-created_at").values_list("id", flat=True)
        page_ids: list[UUID] = list(
            paginator.paginate_queryset(page_id_qs, request, view=self) or []
        )
        if page_ids:
            shown_ids = still_listed_ids(page_ids)
            hydrated_by_id = {
                job.id: job
                for job in with_version_contract(
                    annotate_for_list(
                        HostedHarnessJob.no_workspace_objects.filter(id__in=page_ids)
                    )
                )
            }
            page = [
                hydrated_by_id[job_id]
                for job_id in shown_ids
                if job_id in hydrated_by_id
            ]
        else:
            page = []
        rows = environment_rows(page)
        if getattr(request, "mcp_response", False):
            # What list_environment_runs takes, also before the first run.
            run_tests = {str(job.id): job.run_test_id for job in page}
            rows = [
                {
                    **compact_environment_row(row),
                    "run_test_id": str(run_tests[row["id"]])
                    if run_tests[row["id"]]
                    else None,
                }
                for row in rows
            ]
        response = paginator.get_paginated_response(rows)
        response.data["status_counts"] = counts
        response.data["listed_total"] = listed_total
        return response

    @validated_request(
        query_serializer=HarnessEnvironmentDetailQuerySerializer,
        auto_schema=HarnessEnvironmentDetailAutoSchema,
    )
    def retrieve(self, request, pk=None):
        """One environment: overview, contract, world, scenarios, evaluations, settings.

        Same shape whichever door built it. A section the pipeline has not reached
        yet is null, so the client renders "building" rather than an empty pane. A
        coding agent's read leaves out the held-back cases.
        Designs and adaptations are also read here.
        """
        job = self._job(request, pk, designs=True, adaptations=True)
        if job is None:
            return Response(
                {"detail": "Environment not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        from simulate.services.harness_failure_attribution import viewer_audience

        version = request.validated_query_data["contract_version"]
        hidden = _held_back_from(request, job)
        detail = detail_without(
            environment_detail(
                job,
                contract_version=version,
                audience=viewer_audience(request),
                hidden_scenarios=hidden,
            ),
            hidden,
        )
        if version == 2:
            detail = HarnessEnvironmentDetailV2Serializer(detail).data
        if getattr(request, "mcp_response", False):
            # Whole, a medium environment outgrows the MCP size limit.
            detail = compact_environment(detail)
        return Response(detail)

    @action(detail=True, methods=["patch"], url_path="surface-sites")
    @viewer_denied("edit an environment")
    @validated_request(
        request_serializer=HarnessEnvironmentSurfaceSitesSerializer,
        responses={200: HarnessEnvironmentSurfaceSitesResponseSerializer},
        reject_unknown_fields=True,
    )
    def surface_sites(self, request, pk=None):
        """Update allowed/simulated sites and Browser/CUA surface overrides on an environment."""
        from simulate.services.browser_surface import SurfaceValidationError
        from simulate.services.harness_environment import (
            update_environment_surface_sites,
        )

        job = self._job(request, pk, designs=True)
        if job is None:
            return self._not_found()
        from simulate.services.public_benchmarks import assert_benchmark_mutable

        assert_benchmark_mutable(job)
        try:
            surface = update_environment_surface_sites(
                job,
                dict(request.validated_data),
                user=getattr(request, "user", None)
                if getattr(getattr(request, "user", None), "is_authenticated", False)
                else None,
            )
        except SurfaceValidationError as exc:
            return Response(exc.errors, status=status.HTTP_400_BAD_REQUEST)
        return Response({"surface": surface})

    @viewer_denied("edit an environment")
    @validated_request(
        request_serializer=HarnessEnvironmentRenameSerializer,
        responses={200: HarnessEnvironmentDetailSerializer},
        reject_unknown_fields=True,
    )
    def partial_update(self, request, pk=None):
        """Rename an environment or patch a single inline blocker setting (start_command / session_id)."""
        from simulate.constants.run_plan import RunPlanEditableField
        from simulate.services.harness_agent_settings import patch_environment_settings

        data = request.validated_data
        editing_agent = (
            RunPlanEditableField.START_COMMAND.value in data
            or RunPlanEditableField.SESSION_ID.value in data
        )
        if editing_agent and not live_view_enabled(org=request_organization(request)):
            return Response(
                build_error_envelope(
                    "Simulation live view is not enabled for this organization.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="live_view_disabled",
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        job = self._job(request, pk, designs=not editing_agent)
        if job is None:
            return Response(
                {"detail": "Environment not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        from simulate.services.public_benchmarks import assert_benchmark_mutable

        assert_benchmark_mutable(job)
        updated = patch_environment_settings(
            job,
            name=data.get("name"),
            start_command=data.get(RunPlanEditableField.START_COMMAND.value),
            session_id=data.get(RunPlanEditableField.SESSION_ID.value),
            allowed_egress_domains=data.get("allowed_egress_domains"),
            user=request.user,
        )
        from simulate.services.harness_failure_attribution import viewer_audience

        return Response(environment_detail(updated, audience=viewer_audience(request)))

    @viewer_denied("delete an environment")
    @swagger_auto_schema(responses={204: "Deleted", 409: HarnessLockRefusalSerializer})
    def destroy(self, request, pk=None):
        """Soft-delete an environment, cancelling its run first if one is live.

        Deleting while a sandbox is running would leave that sandbox billing
        against a row nobody can see, so cancellation is requested before the
        row disappears. The authoring archive and the organization's secrets are
        left in place: neither is owned by this row, and other environments may
        reference the same credentials.
        """
        from simulate.services.hosted_harness import delete_environment

        job = self._job(request, pk, designs=True)
        if job is None:
            return Response(
                {"detail": "Environment not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        delete_environment(job)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @viewer_denied("start a paid run")
    @validated_request(
        request_serializer=HarnessRunCreateSerializer,
        manual_parameters=[HARNESS_OPERATION_KEY],
        responses={
            202: HarnessRunSubmitResponseSerializer,
            422: RunLimitRefusalSerializer,
            503: RunNotCreatedErrorSerializer,
        },
        reject_unknown_fields=True,
        serializer_context=credit_unit_context,
    )
    @action(detail=True, methods=["post"])
    def run(self, request, pk=None):
        """Create one new Run for the selected scenarios and trial count."""
        return get_harness_provider().run(request, pk)

    @validated_request(
        query_serializer=RunByIdempotencyKeyQuerySerializer,
        responses={
            200: RunByIdempotencyKeyResponseSerializer,
            404: ApiErrorResponseSerializer,
            501: ApiErrorResponseSerializer,
        },
        operation_id="simulate_api_harness_environments_runs_by_idempotency_key",
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["get"], url_path="runs/by-idempotency-key")
    def runs_by_idempotency_key(self, request, pk=None):
        """Resolve a previously submitted run from its Idempotency-Key header value."""
        organization = request_organization(request)
        if not live_view_enabled(org=organization):
            return Response(
                build_error_envelope(
                    "Simulation live view is not enabled for this organization.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="live_view_disabled",
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        from simulate.selectors.harness_submit import (
            derive_live_run_status,
            find_submitted_run_by_idempotency_key,
        )
        from simulate.selectors.held_back import coding_agent_key

        coder = coding_agent_key(request)
        run = find_submitted_run_by_idempotency_key(
            organization=organization,
            environment_id=pk,
            idempotency_key=request.validated_query_data["key"],
            workspace=request_workspace(request),
            coding_agent_key_id=str(coder.id) if coder is not None else None,
        )
        if run is None:
            return Response(
                build_error_envelope(
                    "Submitted run not found.",
                    status_code=status.HTTP_404_NOT_FOUND,
                    code="not_found",
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            {
                "run_test_id": str(run.run_test_id),
                "test_execution_id": str(run.test_execution_id),
                "status": derive_live_run_status(run).value,
            },
            status=status.HTTP_200_OK,
        )

    @validated_request(
        query_serializer=HarnessRunReportQuerySerializer,
        responses={200: HarnessRunReportSerializer},
        reject_unknown_fields=True,
        operation_description=(
            "The report of one run of a composition, optionally compared with a "
            "baseline run."
        ),
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"runs/(?P<run_id>[0-9a-fA-F-]{36})/report",
    )
    def run_report(self, request, pk=None, run_id=None):
        """A composition run's results, coverage and comparability (contract §7.7).

        A run is addressed by its test execution id, as the other run routes
        are, or by its run id. The baseline may be a run of another composition
        of this organization: comparing two agents means two compositions.
        """
        from django.db.models import Q

        from simulate.services.harness_releases import composition_of
        from simulate.services.harness_run_report import run_manifest, run_report

        def not_found(message):
            return Response(
                build_error_envelope(message, status_code=status.HTTP_404_NOT_FOUND),
                status=status.HTTP_404_NOT_FOUND,
            )

        def not_a_composition(message):
            return Response(
                build_error_envelope(
                    message,
                    status_code=status.HTTP_409_CONFLICT,
                    code="not_a_composition",
                ),
                status=status.HTTP_409_CONFLICT,
            )

        def find_run(identifier, **scope):
            identifier = _uuid_or_none(identifier)
            if identifier is None:
                return None
            return (
                scope_jobs(
                    HostedHarnessJob.no_workspace_objects.filter(
                        organization=request_organization(request),
                        environment__isnull=False,
                        deleted=False,
                        **scope,
                    ),
                    request,
                )
                .filter(Q(test_execution_id=identifier) | Q(run_id=identifier))
                .first()
            )

        job = self._job(request, pk)
        if job is None:
            return not_found("Environment not found")
        if composition_of(job) is None:
            return not_a_composition("Only a composition's runs have a report")
        run = find_run(run_id, environment=job)
        manifest = run_manifest(run) if run is not None else None
        if manifest is None:
            return not_found("Run not found")
        baseline_id = request.validated_query_data.get("baseline")
        baseline_manifest = None
        if baseline_id is not None:
            baseline = find_run(baseline_id)
            if baseline is None:
                return not_found("Baseline run not found")
            baseline_manifest = run_manifest(baseline)
            if baseline_manifest is None:
                return not_a_composition("The baseline is not a composition's run")
        return Response(
            run_report(
                job,
                run,
                manifest,
                baseline_run_id=str(baseline_id) if baseline_id else None,
                baseline_manifest=baseline_manifest,
            )
        )

    def _run_test_job(self, request, pk):
        """The environment and its run test, or the response that refuses the call.

        Evaluations hang off the run test, which authoring creates when it
        registers scenarios, so every evaluation endpoint has the same two ways
        of having nothing to act on.
        """
        job = self._job(request, pk)
        if job is None:
            return None, Response(
                {"detail": "Environment not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not job.run_test_id:
            return None, Response(
                {"detail": "Environment has no evaluations until it finishes building"},
                status=status.HTTP_409_CONFLICT,
            )
        return job, None

    @swagger_auto_schema(responses={200: HarnessEnvironmentAvailableEvalsSerializer})
    @action(detail=True, methods=["get"], url_path="evaluations/available")
    def available_evaluations(self, request, pk=None):
        """The evals this environment could still be graded by.

        The same catalogue authoring chose from, filtered to this environment's
        modality and to the templates the organization can see, minus what is
        already selected. Every entry is addable as it stands: an eval whose
        inputs this modality does not produce is left out rather than offered
        and then refused.
        """
        from simulate.services.harness_evals import addable_evals

        job, refusal = self._run_test_job(request, pk)
        if refusal is not None:
            return refusal
        return Response(
            {
                "evaluations": addable_evals(
                    job.run_test,
                    eval_modality(job),
                    artifact_level=job.artifact_level,
                )
            }
        )

    @viewer_denied("add evaluations")
    @validated_request(
        request_serializer=HarnessEnvironmentAddEvaluationSerializer,
        responses={201: HarnessEnvironmentDetailSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="evaluations")
    def add_evaluation(self, request, pk=None):
        """Grade this environment by one more eval from the catalogue.

        Applies to scenarios graded from here on. Calls that already ran keep
        the verdicts they were given, so adding an eval does not backfill a
        column onto past results.
        """
        from simulate.services.harness_eval_suggestions import (
            add_eval_with_requirement,
        )
        from simulate.services.harness_evals import (
            EvalSelectionFull,
            EvalSelectionRefused,
        )

        job, refusal = self._run_test_job(request, pk)
        if refusal is not None:
            return refusal
        try:
            add_eval_with_requirement(
                job.run_test,
                request.validated_data["name"],
                eval_modality(job),
                required=request.validated_data.get("required"),
                pass_threshold=request.validated_data.get("pass_threshold"),
                artifact_level=job.artifact_level,
            )
        except EvalSelectionFull as full:
            return Response({"detail": str(full)}, status=status.HTTP_409_CONFLICT)
        except EvalSelectionRefused as refused:
            return Response(
                {"detail": str(refused)}, status=status.HTTP_400_BAD_REQUEST
            )
        _touch_content(job)
        from simulate.services.harness_failure_attribution import viewer_audience

        return Response(
            environment_detail(job, audience=viewer_audience(request)),
            status=status.HTTP_201_CREATED,
        )

    @viewer_denied("add evaluations to a run")
    @validated_request(
        request_serializer=HarnessEnvironmentAddEvaluationSerializer,
        responses={202: HarnessEnvironmentRunEvaluationQueuedSerializer},
        reject_unknown_fields=True,
        operation_description=(
            "Add an eval to the environment and grade this run's "
            "already-finished calls with it."
        ),
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"runs/(?P<execution_id>[0-9a-fA-F-]{36})/evaluations",
    )
    def add_run_evaluation(self, request, pk=None, execution_id=None):
        """Add an eval from inside a finished run, and grade that run's calls with it.

        Two things happen inside one ``transaction.atomic()`` block. First, the
        eval is bound: a name this environment already binds, under the
        config's own name or its template's, is used as it stands, with no
        offer gate, no lock and no new row, so an eval a person added from
        outside the harness's offer still grades. Any other name is bound
        exactly as ``add_evaluation`` binds it, with the same gates, refusals,
        lock and idempotency. Second, this run's finished calls are selected
        and stamped for grading.
        Wrapping both together means a failure anywhere in this request rolls
        the bind and the stamps back together: no grading job is ever
        dispatched against a bind that did not survive, because
        ``queue_eval_for_finished_calls`` schedules every dispatch with
        ``transaction.on_commit``, which this outer block is what actually
        commits. A refusal from the bind is returned unchanged and nothing is
        queued or stamped.

        A call is queued for grading unless it already holds a verdict for
        this eval, its own evaluations are still being graded (and the
        scoring clock does not yet count them as stuck), or it was queued
        for this eval within the last ten minutes; the rest are stamped and
        scheduled for dispatch, one grading job each, after this transaction
        commits. Each queued call reads as pending until its verdict lands,
        and a completed run goes back to ``evaluating`` until every call is
        scored again; a failed run stays failed. The answer is the five
        counts, not the environment detail -- the client refetches that
        itself.

        The bind can return an eval config whose ``mapping`` is empty: one
        of the harness's own result columns, bound by ingestion under the
        same name, or a person's eval with no inputs mapped. Neither can be
        graded, so it is refused 400 with its own reason, distinct from the
        "does not produce" refusal, right after the bind and before anything
        is stamped.

        The run is resolved *before* the eval is bound: a request naming a
        run that is not this environment's must leave nothing behind. A run
        that is cancelled or cancelling is refused 409 at the same point: the
        worker would not grade it, so nothing is bound or stamped.
        """
        from django.db import transaction

        from simulate.services.harness_evals import (
            EvalSelectionFull,
            EvalSelectionRefused,
            add_selected_eval,
            regrade_mapping,
            require_recording_if_mapped,
        )
        from simulate.services.harness_run_evals import queue_eval_for_finished_calls

        job, refusal = self._run_test_job(request, pk)
        if refusal is not None:
            return refusal
        identifier = _uuid_or_none(execution_id)
        # A run of this environment is one of its run test's executions, not
        # only the latest: `job.test_execution` holds the most recent one,
        # while a rerun deliberately keeps the same run test
        # (harness_provider.py:1130-1136), so an older run must still be
        # addressable.
        execution = (
            user_executions().filter(id=identifier, run_test_id=job.run_test_id).first()
            if identifier is not None
            else None
        )
        if execution is None:
            return Response(
                {"detail": "Run not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        if execution.status in (
            TestExecution.ExecutionStatus.CANCELLED,
            TestExecution.ExecutionStatus.CANCELLING,
        ):
            # The eval worker never grades a call whose run is cancelled, so
            # binding and stamping here would report queued work that will
            # not happen -- and the stamp would then hide a retry for ten
            # minutes. Refused before the bind, so nothing is left behind.
            return Response(
                {"detail": "Run is cancelled; nothing will be graded"},
                status=status.HTTP_409_CONFLICT,
            )
        modality = eval_modality(job)
        wanted = request.validated_data["name"]
        # Captured before the bind, so a freshly bound config's `updated_at`
        # (set by `auto_now` on insert and on a revived binding's save) reads
        # as after this timestamp, while an idempotent bind's -- an
        # already-bound row returned unchanged -- reads as before it. Under
        # contention, two concurrent clicks can both read
        # `updated_at >= before_bind`, since, when both bind, the second
        # blocks on the run test's `select_for_update` and observes the
        # first's write -- harmless, an extra clock bump, never a missed one.
        before_bind = timezone.now()
        try:
            with transaction.atomic():
                eval_config = _bound_by_name(job.run_test, wanted) or add_selected_eval(
                    job.run_test,
                    wanted,
                    modality,
                    artifact_level=job.artifact_level,
                )
                mapping = regrade_mapping(eval_config)
                if mapping is None:
                    # The bind above can return a row with an empty mapping
                    # -- a harness result column, or a person's eval with no
                    # inputs. A harness suite eval can still be graded, by
                    # the same rule a re-grade uses; anything else has
                    # nothing to grade and gets its own reason before
                    # anything is stamped.
                    transaction.set_rollback(True)
                    return Response(
                        {
                            "detail": (
                                f"{wanted} is bound as a result column and "
                                "has nothing to grade"
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                require_recording_if_mapped(wanted, mapping, job.artifact_level)
                counts = queue_eval_for_finished_calls(
                    execution,
                    eval_config,
                    keep_replaced=True,
                    replaced_by=request.user,
                )
        except EvalSelectionFull as full:
            return Response({"detail": str(full)}, status=status.HTTP_409_CONFLICT)
        except EvalSelectionRefused as refused:
            return Response(
                {"detail": str(refused)}, status=status.HTTP_400_BAD_REQUEST
            )
        # Skipped only when the bind wrote nothing (the idempotent name match
        # returned an already-bound row unchanged) AND nothing was queued --
        # a genuinely no-op repeat. Any other click, including a repeat that
        # queues a call newly eligible since the last one, still bumps it: a
        # click that stamps or dispatches anything is real content movement,
        # the same as `add_evaluation`'s own touch.
        if eval_config.updated_at >= before_bind or counts["queued"]:
            _touch_content(job)
        return Response(counts, status=status.HTTP_202_ACCEPTED)

    @viewer_denied("run evaluations")
    @validated_request(
        request_serializer=HarnessEnvironmentRunEvaluationsSerializer,
        responses={202: HarnessEnvironmentRunEvaluationsQueuedSerializer},
        reject_unknown_fields=True,
        operation_description=(
            "Grade this finished run's calls again with chosen evals of the "
            "environment, without rerunning the calls."
        ),
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"runs/(?P<execution_id>[0-9a-fA-F-]{36})/evaluations/run",
    )
    def run_evaluations(self, request, pk=None, execution_id=None):
        """Grade a finished run's calls again with evals the environment already has.

        The calls are not rerun. Each chosen eval is graded again on every call
        of the run, its previous score is replaced, and the run reads
        ``evaluating`` until grading ends. The run-test page's
        ``run-new-evals`` goes through the same service, so both refuse the
        same evals and queue the same job.

        Every refusal leaves the run as it was, a run with no calls or no
        completed call included; a second click that raced the first is
        refused at the claim, and what it had started writing is rolled back.
        The job check comes before the status read, so that read sees
        whatever a harness job's teardown wrote onto the run. A grading job
        that could not be queued answers 503 after every call's scores and
        the run's status were put back.
        """
        from simulate.services.harness_evals import (
            EvalSelectionRefused,
            is_harness_run_test,
        )
        from simulate.services.run_regrade import (
            RegradeAlreadyRunning,
            RegradeDispatchFailed,
            RegradeEvalNotFound,
            RegradeNoCalls,
            RegradeNoCompletedCall,
            RegradeRefused,
            RegradeStillFinishing,
            regrade_run_evals,
            regrade_still_finishing,
        )

        job, refusal = self._run_test_job(request, pk)
        if refusal is not None:
            return refusal
        identifier = _uuid_or_none(execution_id)
        runs = user_executions().filter(id=identifier, run_test_id=job.run_test_id)
        if identifier is None or not runs.exists():
            return Response(
                build_error_envelope(
                    "Run not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        execution_ids = [str(identifier)]
        harness_run = is_harness_run_test(job.run_test_id)
        try:
            regrade_still_finishing(execution_ids, harness_run=harness_run)
        except RegradeStillFinishing as finishing:
            return Response(
                build_error_envelope(
                    str(finishing), status_code=status.HTTP_409_CONFLICT
                ),
                status=status.HTTP_409_CONFLICT,
            )
        # Read after the job check above, for the teardown reason it gives.
        run_status = runs.values_list("status", flat=True).first()
        if run_status != TestExecution.ExecutionStatus.COMPLETED:
            return Response(
                build_error_envelope(
                    "Only a finished run can be graded again",
                    status_code=status.HTTP_409_CONFLICT,
                ),
                status=status.HTTP_409_CONFLICT,
            )
        eval_config_ids = request.validated_data["eval_config_ids"]
        enable_tool_evaluation = request.validated_data.get("enable_tool_evaluation")
        if enable_tool_evaluation is True and not eval_config_ids:
            agent_definition = job.run_test.agent_definition
            if (
                agent_definition is not None
                and agent_definition.agent_type
                == AgentDefinition.AgentTypeChoices.VOICE
                and agent_definition.latest_version is None
            ):
                return Response(
                    build_error_envelope(
                        "Tool-call evaluation is not available for a voice environment yet",
                        status_code=status.HTTP_409_CONFLICT,
                    ),
                    status=status.HTTP_409_CONFLICT,
                )
        try:
            call_execution_count = regrade_run_evals(
                job.run_test,
                execution_ids,
                {str(identifier): run_status},
                eval_config_ids,
                harness_run=harness_run,
                enable_tool_evaluation=enable_tool_evaluation,
                replaced_by=request.user,
                artifact_level=job.artifact_level,
            )
        except RegradeEvalNotFound:
            # An eval removed between the check above and the service's own.
            return Response(
                build_error_envelope(
                    "Evaluation not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        except (RegradeRefused, EvalSelectionRefused) as refused:
            return Response(
                build_error_envelope(
                    str(refused), status_code=status.HTTP_400_BAD_REQUEST
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        except RegradeNoCalls:
            return Response(
                build_error_envelope(
                    "This run has no calls to grade",
                    status_code=status.HTTP_409_CONFLICT,
                ),
                status=status.HTTP_409_CONFLICT,
            )
        except RegradeNoCompletedCall:
            return Response(
                build_error_envelope(
                    "Nothing to grade again: no call in this run completed.",
                    status_code=status.HTTP_409_CONFLICT,
                ),
                status=status.HTTP_409_CONFLICT,
            )
        except RegradeAlreadyRunning:
            return Response(
                build_error_envelope(
                    "Grading is already running on this run.",
                    status_code=status.HTTP_409_CONFLICT,
                ),
                status=status.HTTP_409_CONFLICT,
            )
        except RegradeDispatchFailed:
            return Response(
                build_error_envelope(
                    "Grading couldn't be started. Try again.",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                ),
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        # Queuing a grade is content movement, as it is for add_run_evaluation.
        _touch_content(job)
        return Response(
            {"call_execution_count": call_execution_count},
            status=status.HTTP_202_ACCEPTED,
        )

    # Pinned: the PATCH below shares this action's path, and DRF names the
    # operations of a two-method action after the path and the method.
    @viewer_denied("remove evaluations")
    @swagger_auto_schema(
        responses={204: "Removed"},
        operation_id="simulate_api_harness-environments_remove_evaluation",
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path=r"evaluations/(?P<eval_config_id>[0-9a-fA-F-]{36})",
    )
    def remove_evaluation(self, request, pk=None, eval_config_id=None):
        """Stop running one eval against this environment.

        Soft-delete only. The verdicts an eval already produced live on the call
        executions and in their receipts, not on this row, so a hard delete would
        leave past runs showing scores for something the environment no longer
        lists. Removing an eval someone added stops future scenarios being
        graded by it and leaves the history it already wrote intact. An eval the
        harness reported itself comes back the next time the harness grades it.
        """
        from simulate.models.eval_config import SimulateEvalConfig

        job, refusal = self._run_test_job(request, pk)
        if refusal is not None:
            return refusal
        config_id = _uuid_or_none(eval_config_id)
        config = (
            SimulateEvalConfig.objects.filter(
                id=config_id, run_test_id=job.run_test_id, deleted=False
            ).first()
            if config_id is not None
            else None
        )
        if config is None:
            return Response(
                {"detail": "Evaluation not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        config.deleted = True
        config.deleted_at = timezone.now()
        config.save(update_fields=["deleted", "deleted_at", "updated_at"])
        _touch_content(job)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @viewer_denied("edit evaluations")
    @validated_request(
        request_serializer=HarnessEnvironmentEvalRequirementSerializer,
        responses={200: HarnessEnvironmentDetailSerializer},
        reject_unknown_fields=True,
        operation_description=(
            "Set whether one added eval is required, and the score from 0 to 1 "
            "it must reach. Either may be sent alone."
        ),
    )
    @action(
        detail=True,
        methods=["patch"],
        url_path=r"evaluations/(?P<eval_config_id>[0-9a-fA-F-]{36})/requirement",
    )
    def eval_requirement(self, request, pk=None, eval_config_id=None):
        from simulate.services.harness_eval_suggestions import set_eval_requirement

        job, refusal = self._run_test_job(request, pk)
        if refusal is not None:
            return refusal
        config_id = _uuid_or_none(eval_config_id)
        updated = (
            set_eval_requirement(
                job.run_test,
                config_id,
                required=request.validated_data.get("required"),
                pass_threshold=request.validated_data.get("pass_threshold"),
            )
            if config_id is not None
            else None
        )
        if updated is None:
            return Response(
                build_error_envelope(
                    "Evaluation not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        _touch_content(job)
        from simulate.services.harness_failure_attribution import viewer_audience

        return Response(environment_detail(job, audience=viewer_audience(request)))

    @viewer_denied("edit evaluations")
    @validated_request(
        request_serializer=HarnessEnvironmentEvalEditSerializer,
        responses={
            200: SimulateEvalConfigResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
        request_methods=["PATCH"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_edit_evaluation",
        operation_description=(
            "Change one eval of this environment. Never grades anything; "
            "grade a run again afterwards to refresh its scores."
        ),
    )
    @remove_evaluation.mapping.patch
    def edit_evaluation(self, request, pk=None, eval_config_id=None):
        """Change one eval's name, settings, inputs or judge model.

        The run-test page's eval edit goes through the same service, so the
        checks and their sentences are the same, but nothing here grades:
        grading a run again is ``runs/{id}/evaluations/run``.

        A harness-managed column is refused with 409 whatever the body says.
        A mapped eval may not have all of its inputs cleared. Every refusal
        comes before the row is saved.
        """
        from django.db import transaction

        from simulate.models.eval_config import SimulateEvalConfig
        from simulate.serializers.run_test import SimulateEvalConfigSimpleSerializer
        from simulate.services.eval_config_edit import (
            HARNESS_RESULT_COLUMN,
            EvalConfigEditRefused,
            harness_column_refusal,
            has_own_mapping,
            keeps_own_mapping,
            update_eval_config,
        )
        from simulate.services.harness_evals import (
            EvalSelectionRefused,
            require_recording_if_mapped,
        )

        job, refusal = self._run_test_job(request, pk)
        if refusal is not None:
            return refusal
        config_id = _uuid_or_none(eval_config_id)
        config = (
            SimulateEvalConfig.objects.select_related("eval_template")
            .filter(id=config_id, run_test_id=job.run_test_id, deleted=False)
            .first()
            if config_id is not None
            else None
        )
        if config is None:
            return Response(
                build_error_envelope(
                    "Evaluation not found", status_code=status.HTTP_404_NOT_FOUND
                ),
                status=status.HTTP_404_NOT_FOUND,
            )
        name = config.name or "This evaluation"
        harness_refusal = harness_column_refusal(config)
        if harness_refusal is not None:
            return Response(
                build_error_envelope(
                    harness_refusal,
                    status_code=status.HTTP_409_CONFLICT,
                    code=HARNESS_RESULT_COLUMN,
                ),
                status=status.HTTP_409_CONFLICT,
            )
        if not request.validated_data:
            return Response(
                build_error_envelope(
                    "Nothing to change", status_code=status.HTTP_400_BAD_REQUEST
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        had_mapping = has_own_mapping(config)
        keep_mapping = keeps_own_mapping(name) if had_mapping else None

        def before_save(edited):
            if keep_mapping is not None:
                keep_mapping(edited)
            if "mapping" in request.validated_data:
                require_recording_if_mapped(name, edited.mapping, job.artifact_level)

        try:
            with transaction.atomic():
                update_eval_config(
                    config,
                    request.validated_data,
                    organization=request_organization(request),
                    workspace=request_workspace(request),
                    before_save=before_save,
                )
                _touch_content(job)
        except (EvalConfigEditRefused, EvalSelectionRefused) as refused:
            return Response(
                build_error_envelope(
                    str(refused), status_code=status.HTTP_400_BAD_REQUEST
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(SimulateEvalConfigSimpleSerializer(config).data)

    @viewer_denied("change the tool call evaluation")
    @validated_request(
        request_serializer=HarnessEnvironmentToolCallEvaluationSerializer,
        responses={200: HarnessEnvironmentDetailSerializer},
        reject_unknown_fields=True,
        operation_description=(
            "Turn the tool-call judge on or off for this environment. "
            "Returns the full environment detail. Turning it on is refused "
            "for a hosted voice environment with no agent version yet."
        ),
    )
    @action(detail=True, methods=["put"], url_path="evaluations/tool-call")
    def set_tool_call_evaluation(self, request, pk=None):
        """Turn the tool-call judge on or off for this environment.

        Deliberately not an eval: it sets a single column on the run test
        (``RunTest.enable_tool_evaluation``), never offered by ``available``,
        never listed in ``evaluations.selected``, and never counted against
        the cap of eight.

        What "on" costs is worth saying out loud: every call the environment
        produces is read once more by a judge that grades the tools the agent
        reached for. Its output goes to ``tool_outputs``, not where verdicts
        live, so this can never touch a stored verdict.

        ``PUT`` rather than ``PATCH``: the body carries the whole state of the
        switch, so the same request twice leaves the same result, and the
        response is the whole environment detail so the client doesn't have
        to refetch.

        Past calls are untouched either way. Turning it on is refused, 409,
        for a hosted voice environment whose agent definition has no version
        yet; turning it off is always allowed.
        """
        from django.db import transaction

        job, refusal = self._run_test_job(request, pk)
        if refusal is not None:
            return refusal
        enable_tool_evaluation = request.validated_data["enable_tool_evaluation"]
        if enable_tool_evaluation:
            agent_definition = job.run_test.agent_definition
            if (
                agent_definition is not None
                and agent_definition.agent_type
                == AgentDefinition.AgentTypeChoices.VOICE
                and agent_definition.latest_version is None
            ):
                return Response(
                    {
                        "detail": "Tool-call evaluation is not available for a voice environment yet"
                    },
                    status=status.HTTP_409_CONFLICT,
                )
        # `job.run_test` caches the instance, so `environment_detail` below
        # reports the value this request just wrote without a second query.
        run_test = job.run_test
        run_test.enable_tool_evaluation = enable_tool_evaluation
        with transaction.atomic():
            run_test.save(update_fields=["enable_tool_evaluation", "updated_at"])
            # Unconditional, like the add and the remove: one rule for the
            # list's clock beats a special case for a no-op request.
            _touch_content(job)
        from simulate.services.harness_failure_attribution import viewer_audience

        return Response(environment_detail(job, audience=viewer_audience(request)))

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
        """Normalized build sandbox logs for one environment."""
        refused = refuse_coding_agent_logs(request)
        if refused is not None:
            return refused
        job = self._job(request, pk, designs=True, adaptations=True)
        if job is None or job.verify_of_id is not None:
            return self._not_found()
        from simulate.services.harness_failure_attribution import viewer_audience

        filters, download = filters_from_request(request)
        payload = build_job_sandbox_logs(
            job,
            scope="build",
            filters=filters,
            audience=viewer_audience(request),
        )
        return sandbox_log_response(
            request,
            payload,
            download=download,
            filename_stem=f"environment-{job.id}",
        )
