import structlog
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.error_localizer_model import (
    ErrorLocalizerStatus,
)
from model_hub.models.evaluation import Evaluation, StatusChoices
from tfc.constants.levels import Level
from tfc.constants.roles import RolePermissions
from tfc.middleware.workspace_context import restored_workspace_context
from tfc.temporal import temporal_activity
from tracer.models.custom_eval_config import (
    CustomEvalConfig,
    InlineEval,
    InLineEvalStatus,
)
from tracer.models.observation_span import EvalLogger, ObservationSpan

logger = structlog.get_logger(__name__)


def span_in_scope(span, organization_id, workspace=None) -> bool:
    """Whether ``span`` (loaded with its project and its trace's project) is
    in a live project of ``organization_id`` and, when given, of
    ``workspace``.

    The eval result is written onto the span's trace too, so the trace must
    be in the span's organization. It may be in another project of that
    organization: a trace can be moved between projects while its spans
    stay. A default workspace also holds the organization's projects in no
    workspace and those of any other default workspace in the organization,
    as in the request workspace scope.
    """
    project = span.project
    if organization_id is None or project is None or project.deleted:
        return False
    if project.organization_id != organization_id:
        return False
    if (
        span.trace_id is not None
        and span.trace.project.organization_id != project.organization_id
    ):
        return False
    if workspace is None:
        return True
    # A workspace of another organization holds none of this one's projects.
    if workspace.organization_id != organization_id:
        return False
    if project.workspace_id == workspace.id:
        return True
    if not getattr(workspace, "is_default", False):
        return False
    project_workspace = project.workspace
    return project_workspace is None or (
        project_workspace.is_default
        and project_workspace.organization_id == organization_id
    )


def _is_workspace_unpinned(evaluation: Evaluation | None) -> bool:
    """Whether ``evaluation`` came from a workspace-less API key without an
    explicit workspace selector, so its stored workspace reflects the user's
    UI workspace rather than a fixed scope."""
    if evaluation is None:
        return False
    trace_data = evaluation.trace_data
    return isinstance(trace_data, dict) and bool(trace_data.get("workspace_unpinned"))


def _user_can_write_span_workspace(user, span, organization_id) -> bool:
    """Whether ``user`` currently holds live write permission on ``span``'s
    workspace inside ``organization_id``."""
    if not span_in_scope(span, organization_id):
        return False
    if user is None or not getattr(user, "is_active", False):
        return False

    project_workspace = span.project.workspace
    if project_workspace is not None and (
        project_workspace.deleted
        or not project_workspace.is_active
        or project_workspace.organization_id != organization_id
    ):
        return False

    membership = (
        OrganizationMembership.no_workspace_objects.using("default")
        .filter(user=user, organization_id=organization_id, is_active=True)
        .first()
    )
    if membership is None:
        return False
    if membership.level_or_legacy >= Level.ADMIN:
        return True

    membership_q = Q(organization_membership=membership)
    membership_q |= Q(organization_membership__isnull=True)
    grants = WorkspaceMembership.no_workspace_objects.using("default").filter(
        membership_q,
        user=user,
        workspace__organization_id=organization_id,
        workspace__is_active=True,
        workspace__deleted=False,
        is_active=True,
    )
    if project_workspace is not None:
        grants = grants.filter(workspace=project_workspace)
    else:
        grants = grants.filter(workspace__is_default=True)

    for grant in grants:
        if grant.level is not None:
            if grant.level >= Level.WORKSPACE_MEMBER:
                return True
        elif grant.role in RolePermissions.WRITE_ACCESS_ROLES:
            return True
    return False


def _template_usable_in_project(eval_template, project) -> bool:
    """A system template, one of no organization, or one of the project's
    own organization."""
    from model_hub.models.choices import OwnerChoices

    if eval_template.owner == OwnerChoices.SYSTEM.value:
        return True
    return eval_template.organization_id in (None, project.organization_id)


def _fail_inline_evals_on_other_org_spans():
    """Mark FAILED the pending inline evals whose span is in another
    organization.

    Span ids are primary keys, so such a span can never become one of the
    inline eval's own organization. Nothing is written for these evals.
    """
    span_exists = ObservationSpan.objects.filter(id=OuterRef("span_id"), deleted=False)
    span_in_own_org = ObservationSpan.objects.filter(
        id=OuterRef("span_id"),
        deleted=False,
        project__organization_id=OuterRef("organization_id"),
    )
    with transaction.atomic():
        candidate_ids = (
            InlineEval.objects.filter(status=InLineEvalStatus.PENDING)
            .filter(Exists(span_exists))
            .filter(~Exists(span_in_own_org))
            .values_list("id", flat=True)
        )
        failed_ids = list(
            InlineEval.objects.select_for_update(skip_locked=True)
            .filter(id__in=candidate_ids, status=InLineEvalStatus.PENDING)
            .values_list("id", flat=True)
        )
        if failed_ids:
            InlineEval.objects.filter(id__in=failed_ids).update(
                status=InLineEvalStatus.FAILED
            )

    if failed_ids:
        logger.warning(
            "inline_eval_span_outside_organization",
            inline_eval_ids=[str(eval_id) for eval_id in failed_ids],
        )


@temporal_activity(
    max_retries=0,
    time_limit=3600 * 3,
    queue="tasks_s",
)
def process_in_line_evals():
    """
    Process all pending inline evaluations that have a corresponding ObservationSpan.
    For evaluations with error_localizer_enabled=True, wait until the error_localizer task is completed.
    """
    _fail_inline_evals_on_other_org_spans()

    evals_to_process = []
    with transaction.atomic():
        processible_eval_ids = (
            InlineEval.objects.filter(
                status=InLineEvalStatus.PENDING,
            )
            .filter(evaluation__isnull=False)
            .filter(
                # Only a span in the inline eval's own organization.
                Exists(
                    ObservationSpan.objects.filter(
                        id=OuterRef("span_id"),
                        deleted=False,
                        project__organization_id=OuterRef("organization_id"),
                    )
                )
            )
            .filter(
                # Either error_localizer is not enabled, or it's enabled and in a final state (completed/failed/skipped)
                Q(evaluation__error_localizer_enabled=False)
                | Q(evaluation__error_localizer_enabled__isnull=True)
                | Q(
                    evaluation__error_localizer_enabled=True,
                    evaluation__error_localizer__status__in=[
                        ErrorLocalizerStatus.COMPLETED,
                        ErrorLocalizerStatus.FAILED,
                        ErrorLocalizerStatus.SKIPPED,
                    ],
                )
            )
            .values_list("id", flat=True)
        )

        # Now lock and fetch the objects
        evals_to_process = list(
            InlineEval.objects.prefetch_related(
                "evaluation",
                "evaluation__error_localizer",
                "evaluation__user",
                "workspace",
            )
            .select_for_update(skip_locked=True)
            .filter(id__in=processible_eval_ids, status=InLineEvalStatus.PENDING)
        )

        if not evals_to_process:
            logger.info("No pending inline evaluations found after locking")
            return

        eval_ids = [e.id for e in evals_to_process]

        InlineEval.objects.filter(id__in=eval_ids).update(
            status=InLineEvalStatus.PROCESSING
        )

    span_ids = [eval.span_id for eval in evals_to_process]
    organization_ids = {eval.organization_id for eval in evals_to_process}
    # Primary, like the Exists() that selected these evals: a span ingested a
    # moment ago may not be on the replica yet. A span whose trace is in
    # another organization is left out, so its inline eval fails below.
    spans = (
        ObservationSpan.objects.using("default")
        .filter(id__in=span_ids, project__organization_id__in=organization_ids)
        .filter(trace__project__organization_id=F("project__organization_id"))
        .select_related("project", "project__workspace", "trace", "trace__project")
    )
    spans_map = {str(span.id): span for span in spans}

    eval_loggers_to_create = []
    inline_evals_to_update = []

    for inline_eval in evals_to_process:
        span = spans_map.get(str(inline_eval.span_id))

        # this case should not happen, but just in case
        if not span:
            logger.warning(
                f"Span for inline eval {inline_eval.id} disappeared during processing."
            )
            inline_eval.status = InLineEvalStatus.FAILED
            inline_evals_to_update.append(inline_eval)
            continue

        # The span must be in the inline eval's organization and, when it has
        # one, its workspace; otherwise nothing is written.
        if not span_in_scope(span, inline_eval.organization_id, inline_eval.workspace):
            logger.warning(
                "inline_eval_span_out_of_scope",
                inline_eval_id=str(inline_eval.id),
                organization_id=str(inline_eval.organization_id),
            )
            inline_eval.status = InLineEvalStatus.FAILED
            inline_evals_to_update.append(inline_eval)
            continue

        resolved_workspace = inline_eval.workspace
        evaluation = inline_eval.evaluation
        if inline_eval.workspace_id is None and _is_workspace_unpinned(evaluation):
            eval_user = evaluation.user if evaluation is not None else None
            if not _user_can_write_span_workspace(
                eval_user, span, inline_eval.organization_id
            ):
                logger.warning(
                    "inline_eval_span_workspace_write_denied",
                    inline_eval_id=str(inline_eval.id),
                    organization_id=str(inline_eval.organization_id),
                )
                inline_eval.status = InLineEvalStatus.FAILED
                inline_evals_to_update.append(inline_eval)
                continue
            resolved_workspace = span.project.workspace

        try:
            logger_kwargs = _get_logger_kwargs(inline_eval, span)
            eval_loggers_to_create.append(EvalLogger(**logger_kwargs))

            if inline_eval.workspace_id is None and resolved_workspace is not None:
                inline_eval.workspace = resolved_workspace
            inline_eval.status = InLineEvalStatus.COMPLETED
            inline_evals_to_update.append(inline_eval)

        except Exception as e:
            logger.error(f"Failed to process inline eval {inline_eval.id}: {e}")
            inline_eval.status = InLineEvalStatus.FAILED
            inline_evals_to_update.append(inline_eval)

    if eval_loggers_to_create:
        EvalLogger.objects.bulk_create(eval_loggers_to_create)

    if inline_evals_to_update:
        InlineEval.objects.bulk_update(inline_evals_to_update, ["status", "workspace"])

    logger.info(f"Processed {len(evals_to_process)} inline evaluations")


def _get_logger_kwargs(inline_eval: InlineEval, span: ObservationSpan):
    """
    Get the logger kwargs for the inline eval.
    """
    eval_template = inline_eval.evaluation.eval_template
    # A config made here is run again later by eval tasks and re-runs in the
    # span's project, so it may only use a template that project can use.
    if not _template_usable_in_project(eval_template, span.project):
        raise ValueError("Eval template is not available in the span's project")

    custom_eval_config, _ = CustomEvalConfig.objects.get_or_create(
        name=inline_eval.custom_eval_name,
        project=span.project,
        defaults={"eval_template": eval_template},
    )

    failure = inline_eval.evaluation.status == StatusChoices.FAILED
    output_metadata = inline_eval.evaluation.metadata or {}

    if (
        inline_eval.evaluation.error_localizer_enabled
        and inline_eval.evaluation.error_localizer
        and inline_eval.evaluation.error_localizer.status
        == ErrorLocalizerStatus.COMPLETED
    ):
        error_localizer_task = inline_eval.evaluation.error_localizer
        output_metadata.update(
            {
                "error_analysis": error_localizer_task.error_analysis,
                "selected_input_key": error_localizer_task.selected_input_key,
                "input_types": error_localizer_task.input_types,
                "input_data": error_localizer_task.input_data,
            }
        )

    logger_kwargs = {
        "trace": span.trace,
        "observation_span": span,
        "custom_eval_config": custom_eval_config,
        "output_metadata": output_metadata,
        "results_explanation": inline_eval.evaluation.value,
        "eval_explanation": inline_eval.evaluation.reason,
        "output_float": inline_eval.evaluation.output_float,
        "output_bool": inline_eval.evaluation.output_bool,
        "output_str_list": inline_eval.evaluation.output_str_list or [],
        "output_str": inline_eval.evaluation.output_str,
        "error": failure,
    }

    from evaluations.result_status import is_skipped
    from tracer.models.observation_span import EvalEntryStatus

    if not failure and is_skipped(output_metadata):
        logger_kwargs.update(
            status=EvalEntryStatus.SKIPPED,
            skipped_reason="not_applicable",
            output_bool=None,
            output_float=None,
            output_str=None,
            output_str_list=[],
        )
    return logger_kwargs


def trigger_inline_eval(evaluation: Evaluation):
    if not evaluation.trace_data:
        logger.info(
            f"Skipping inline eval creation for evaluation {evaluation.id}: trace_data is None"
        )
        return

    span_id = evaluation.trace_data.get("span_id")
    custom_eval_name = evaluation.trace_data.get("custom_eval_name")

    if not span_id or not custom_eval_name:
        logger.warning(
            f"Skipping inline eval creation for evaluation {evaluation.id}: missing span_id or custom_eval_name"
        )
        return

    workspace_unpinned = _is_workspace_unpinned(evaluation)

    # A span ingested after the eval is not here yet: the inline eval waits
    # for it, and processing checks its organization then. A span already
    # here must be in the evaluation's organization and workspace, with its
    # trace in the same organization. For a workspace-less API key without an
    # explicit workspace selector, a span in another workspace of the same
    # organization is allowed when the caller can write there, and the inline
    # eval records the span's workspace instead of the UI's current workspace.
    span = (
        ObservationSpan.no_workspace_objects.using("default")
        .filter(id=span_id)
        .select_related("project", "project__workspace", "trace", "trace__project")
        .first()
    )
    inline_workspace = evaluation.workspace
    if workspace_unpinned:
        if span is None:
            inline_workspace = None
        elif _user_can_write_span_workspace(
            evaluation.user, span, evaluation.organization_id
        ):
            inline_workspace = span.project.workspace
        else:
            logger.warning(
                "inline_eval_span_out_of_scope",
                evaluation_id=str(evaluation.id),
                organization_id=str(evaluation.organization_id),
            )
            return
    elif span is not None and not span_in_scope(
        span, evaluation.organization_id, evaluation.workspace
    ):
        logger.warning(
            "inline_eval_span_out_of_scope",
            evaluation_id=str(evaluation.id),
            organization_id=str(evaluation.organization_id),
        )
        return

    with restored_workspace_context(workspace=inline_workspace):
        inline_eval = InlineEval.objects.create(
            organization=evaluation.organization,
            workspace=inline_workspace,
            span_id=span_id,
            custom_eval_name=custom_eval_name,
            evaluation=evaluation,
        )

    logger.info(
        f"Created inline eval {inline_eval.id} for span {span_id} with custom eval {custom_eval_name}"
    )
