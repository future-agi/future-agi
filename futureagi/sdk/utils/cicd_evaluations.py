import structlog
from django.db import transaction
from django.db.models import Avg, Case, Count, Q, When
from django.db.models.functions import JSONObject, NullIf

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.serializers.eval_ci_cd import eval_template_scope_q
from sdk.utils.async_evaluations import _handle_async_eval
from tfc.middleware.workspace_context import get_current_organization
from tracer.models.eval_ci_cd import EvaluationResult, EvaluationRun

logger = structlog.get_logger(__name__)


def create_evaluations(
    evaluation_run_id,
    organization_id,
    user_id,
    eval_data_list,
    workspace_id=None,
):
    """
    Create Evaluation and EvaluationResult objects for a given EvaluationRun.

    Note: This is now a regular function (not a Celery task). The actual evaluation
    processing is handled by Temporal workflows triggered from _handle_async_eval.
    """
    try:
        evaluation_run = EvaluationRun.no_workspace_objects.select_related(
            "project", "workspace"
        ).get(id=evaluation_run_id)
        organization = Organization.objects.get(id=organization_id)
        user = User.objects.get(id=user_id)
        workspace: Workspace | None = (
            Workspace.no_workspace_objects.get(
                id=workspace_id,
                organization_id=organization.id,
            )
            if workspace_id is not None
            else evaluation_run.workspace
        )

        all_eval_ids = []
        with transaction.atomic():
            for item in eval_data_list:
                eval_template = item.get("eval_template_obj")
                if eval_template is None:
                    template_qs = EvalTemplate.no_workspace_objects.filter(
                        eval_template_scope_q(organization, workspace)
                    )
                    eval_template_id = item.get("eval_template_id")
                    if eval_template_id is not None:
                        eval_template = template_qs.get(id=eval_template_id)
                    else:
                        eval_template = template_qs.get(name=item["eval_template"])

                # _handle_async_eval now triggers Temporal workflows internally
                result = _handle_async_eval(
                    eval_template=eval_template,
                    inputs=item["inputs"],
                    model=item.get("model_name"),
                    user=user,
                    workspace=workspace,
                    span_id=None,
                    custom_eval_name=None,
                    trace_eval=False,
                    is_batched=True,
                    eval_config=item.get("config", {}),
                    organization=organization,
                )

                eval_ids = [
                    ev.get("eval_id")
                    for group in result
                    for ev in group.get("evaluations", [])
                ]
                all_eval_ids.extend(eval_ids)

            evaluations_to_link = Evaluation.no_workspace_objects.filter(
                id__in=all_eval_ids
            )
            evaluation_results = [
                EvaluationResult(
                    evaluation_run=evaluation_run,
                    evaluation=ev,
                    organization=organization,
                    workspace=workspace,
                )
                for ev in evaluations_to_link
            ]
            EvaluationResult.objects.bulk_create(evaluation_results)

    except Exception as e:
        logger.exception(f"Error in create_evaluations: {e}")


def create_evaluation_run(validated_data, user):
    """
    Synchronously creates an EvaluationRun and dispatches an async task
    to create the associated evaluations and results.
    """
    project = validated_data["project"]
    version = validated_data["version"]
    eval_data_list = validated_data["eval_data"]

    _org = (
        validated_data.get("organization")
        or project.organization
        or get_current_organization()
        or user.organization
    )
    workspace = validated_data.get("workspace")
    if workspace is None:
        workspace = project.workspace

    evaluation_run = EvaluationRun.objects.create(
        project=project,
        version=version,
        organization=_org,
        workspace=workspace,
    )

    eval_data_for_task = [
        {
            "eval_template": item["eval_template"],
            "eval_template_obj": item.get("eval_template_obj"),
            "eval_template_id": (
                str(item["eval_template_obj"].id)
                if item.get("eval_template_obj") is not None
                else item.get("eval_template_id")
            ),
            "inputs": item["inputs"],
            "model_name": item.get("model_name"),
            "config": item.get("config", {}),
        }
        for item in eval_data_list
    ]

    # Call directly (Temporal workflows are started internally by _handle_async_eval)
    create_evaluations(
        evaluation_run_id=str(evaluation_run.id),
        organization_id=str(_org.id),
        user_id=str(user.id),
        eval_data_list=eval_data_for_task,
        workspace_id=str(workspace.id) if workspace is not None else None,
    )

    return evaluation_run


def is_evaluation_run_processing(evaluation_run):
    exists = (
        Evaluation.objects.filter(ci_cd_result__evaluation_run=evaluation_run)
        .exclude(status__in=[StatusChoices.COMPLETED, StatusChoices.FAILED])
        .exists()
    )

    return exists


def get_evaluation_run_summary(evaluation_run):
    eval_results = Evaluation.objects.filter(
        ci_cd_result__evaluation_run=evaluation_run, status=StatusChoices.COMPLETED
    )
    templates = eval_results.values(
        "eval_template__name", "eval_template__config", "eval_template__choices"
    ).distinct()

    aggregations = {}
    for template in templates:
        template_name = template["eval_template__name"]
        output_type = template["eval_template__config"].get("output", "score")

        if output_type == "score":
            aggregations[f"{template_name}"] = Avg(
                "output_float", filter=Q(eval_template__name=template_name)
            )

        elif output_type == "Pass/Fail":
            aggregations[f"{template_name}"] = (
                100.0
                * Count(
                    Case(When(output_bool=True, then=1)),
                    filter=Q(eval_template__name=template_name),
                )
                / Count("id", filter=Q(eval_template__name=template_name))
            )

        elif output_type == "choices":
            choices = template["eval_template__choices"] or []
            choice_aggregations = {}
            for choice in choices:
                choice_aggregations[choice] = (
                    100.0
                    * Count(
                        Case(When(output_str_list__contains=[choice], then=1)),
                        filter=Q(eval_template__name=template_name),
                    )
                    / Count("id", filter=Q(eval_template__name=template_name))
                )
            aggregations[f"{template_name}"] = JSONObject(**choice_aggregations)

    summary = eval_results.aggregate(**aggregations)
    return summary


def are_evaluation_runs_processing(evaluation_runs):
    """
    Check if any of the given evaluation runs are still processing.
    Returns True if any are processing, False if all are completed.
    """
    if not evaluation_runs:
        return False

    evaluation_run_ids = [run.id for run in evaluation_runs]

    return (
        Evaluation.objects.filter(ci_cd_result__evaluation_run__in=evaluation_run_ids)
        .exclude(status__in=[StatusChoices.COMPLETED, StatusChoices.FAILED])
        .exists()
    )


def get_evaluation_runs_summaries(evaluation_runs):
    """
    Get summaries for multiple evaluation runs using a single optimized database query.
    Returns a dictionary with run id as key and summary as value. Runs from
    different projects can share a version, so the version is not a key.
    """
    if not evaluation_runs:
        return {}

    evaluation_run_ids = [run.id for run in evaluation_runs]

    eval_templates = EvalTemplate.no_workspace_objects.filter(
        id__in=Evaluation.objects.filter(
            ci_cd_result__evaluation_run__in=evaluation_run_ids,
            status=StatusChoices.COMPLETED,
        )
        .values_list("eval_template_id", flat=True)
        .distinct()
    )

    base_query = EvaluationRun.objects.filter(id__in=evaluation_run_ids).select_related(
        "project"
    )

    for template in eval_templates:
        config = template.config or {}
        output_type = config.get("output", "score")
        choices = template.choices or []

        if output_type == "score":
            base_query = base_query.annotate(
                **{
                    f"template_{template.id}": Avg(
                        "results__evaluation__output_float",
                        filter=Q(
                            results__evaluation__eval_template_id=template.id,
                            results__evaluation__status=StatusChoices.COMPLETED,
                        ),
                    )
                    * 100
                }
            )

        elif output_type == "Pass/Fail":
            total_count = Count(
                "results__evaluation__id",
                filter=Q(
                    results__evaluation__eval_template_id=template.id,
                    results__evaluation__status=StatusChoices.COMPLETED,
                ),
            )
            pass_count = Count(
                "results__evaluation__id",
                filter=Q(
                    results__evaluation__eval_template_id=template.id,
                    results__evaluation__status=StatusChoices.COMPLETED,
                    results__evaluation__output_bool=True,
                ),
            )

            base_query = base_query.annotate(
                **{
                    f"template_{template.id}": 100.0
                    * pass_count
                    / NullIf(total_count, 0)
                }
            )

        elif output_type == "choices":
            choice_annotations = {}
            total_count = Count(
                "results__evaluation__id",
                filter=Q(
                    results__evaluation__eval_template_id=template.id,
                    results__evaluation__status=StatusChoices.COMPLETED,
                ),
            )

            for choice in choices:
                choice_count = Count(
                    "results__evaluation__id",
                    filter=Q(
                        results__evaluation__eval_template_id=template.id,
                        results__evaluation__status=StatusChoices.COMPLETED,
                        results__evaluation__output_str_list__contains=[choice],
                    ),
                )
                choice_annotations[f"{choice}"] = (
                    100.0 * choice_count / NullIf(total_count, 0)
                )

            base_query = base_query.annotate(
                **{
                    f"template_{template.id}_count": total_count,
                    f"template_{template.id}": Case(
                        When(
                            **{f"template_{template.id}_count__gt": 0},
                            then=JSONObject(**choice_annotations),
                        ),
                        default=None,
                    ),
                }
            )

    summaries = {}

    for evaluation_run in base_query:
        summary = summaries[evaluation_run.id] = {}

        for template in eval_templates:
            template_name = template.name
            value = getattr(evaluation_run, f"template_{template.id}", None)

            if value is not None:
                summary[template_name] = value

    for run in evaluation_runs:
        summaries.setdefault(run.id, {})

    return summaries
