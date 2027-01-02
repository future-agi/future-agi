import math
import sys

from django.db import transaction
from django.db.models import Avg, Case, Count, Q, When
from django.db.models.functions import JSONObject, NullIf

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.evaluation import Evaluation, StatusChoices
from sdk.serializers.eval_ci_cd import eval_template_scope_q
from sdk.utils.async_evaluations import _handle_async_eval
from sdk.utils.cicd_verdict import build_gate_config
from tfc.middleware.workspace_context import get_current_organization
from tfc.routers import force_primary
from tracer.models.eval_ci_cd import EvaluationResult, EvaluationRun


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

    Raises when the evaluations cannot be created or linked, and when an item
    yields no evaluations, so the caller can refuse the run.
    """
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
            if not eval_ids:
                raise ValueError("Each eval_data item must create an evaluation.")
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


def create_evaluation_run(validated_data, user):
    """
    Synchronously creates an EvaluationRun with its evaluations and results.

    The run and its rows are stored together or not at all. Workflows start once
    they are committed, and an error reaches the caller with nothing stored.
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

    # create_evaluations reads the uncommitted run back, which only the primary has.
    with force_primary(), transaction.atomic():
        evaluation_run = EvaluationRun.objects.create(
            project=project,
            version=version,
            organization=_org,
            workspace=workspace,
            eval_data=build_gate_config(validated_data),
        )
        # Call directly (Temporal workflows are started internally by
        # _handle_async_eval)
        create_evaluations(
            evaluation_run_id=str(evaluation_run.id),
            organization_id=str(_org.id),
            user_id=str(user.id),
            eval_data_list=eval_data_for_task,
            workspace_id=str(workspace.id) if workspace is not None else None,
        )

    return evaluation_run


def find_evaluation_runs(projects, versions, organization, workspace):
    """
    The organization's runs of ``projects`` for ``versions``, and the
    requested versions they have no run for, sorted. ``projects`` are the ones
    the request may use (sdk/serializers/eval_ci_cd.py, observe_projects_named),
    so another organization's or a soft-deleted project's runs count as missing.
    """
    in_workspace = Q(workspace=workspace)
    if workspace.is_default:
        # As its projects: an older run may carry no workspace.
        in_workspace |= Q(workspace__isnull=True)
    evaluation_runs = list(
        EvaluationRun.no_workspace_objects.filter(
            in_workspace,
            project__in=projects,
            version__in=versions,
            organization=organization,
            deleted=False,
        ).select_related("project")
    )
    found_versions = {run.version for run in evaluation_runs}
    missing_versions = sorted(set(versions) - found_versions)
    return evaluation_runs, missing_versions


def baseline_run_exists(project, baseline_version):
    """Whether ``project`` (already scoped to the caller) has a run for the version."""
    return EvaluationRun.objects.filter(
        project=project, version=baseline_version
    ).exists()


def is_evaluation_run_processing(evaluation_run):
    exists = (
        Evaluation.objects.filter(ci_cd_result__evaluation_run=evaluation_run)
        .exclude(status__in=[StatusChoices.COMPLETED, StatusChoices.FAILED])
        .exists()
    )

    return exists


def get_evaluation_run_summary(evaluation_run):
    return _run_summaries([evaluation_run], score_scale=1)[evaluation_run.id]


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
    return _run_summaries(evaluation_runs, score_scale=100)


def _run_summaries(evaluation_runs, *, score_scale):
    """The single-run endpoint reports fractional scores; the batch reports percent."""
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
                    * score_scale
                }
            )

        elif output_type == "Pass/Fail":
            total_count = Count(
                "results__evaluation__output_bool",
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
            # Old writers stored Passed/Failed choices in output_bool. Use
            # that fallback only for a choice run without any selected text.
            scalar = Q(results__evaluation__output_str__gt="")
            multiple = Q(results__evaluation__output_str_list__0__isnull=False)
            legacy = (
                Q(
                    results__evaluation__output_type="choices",
                    results__evaluation__output_bool__isnull=False,
                )
                & ~scalar
                & ~multiple
            )
            # Before typed skip writes, the display text was stored as a
            # choice. The metadata is either a JSON object or JSON text.
            skipped = (
                Q(results__evaluation__metadata__contains={"skipped": True})
                | Q(results__evaluation__metadata__contains={"status": "skipped"})
                | Q(
                    results__evaluation__metadata__in=[
                        '{"status": "skipped", "skipped": true}',
                        '{"status":"skipped","skipped":true}',
                    ]
                )
            )
            assessed = (
                Q(
                    results__evaluation__eval_template_id=template.id,
                    results__evaluation__status=StatusChoices.COMPLETED,
                )
                & (scalar | multiple | legacy)
                & ~(
                    Q(
                        results__evaluation__output_str="N/A",
                        results__evaluation__metadata__isnull=False,
                    )
                    & skipped
                )
            )
            total_count = Count("results__evaluation__id", filter=assessed)
            for choice in choices:
                match = Q(results__evaluation__output_str=choice) | Q(
                    results__evaluation__output_str_list__contains=[choice]
                )
                if choice in ("Passed", "Failed"):
                    match |= legacy & Q(
                        results__evaluation__output_bool=choice == "Passed"
                    )
                choice_count = Count("results__evaluation__id", filter=assessed & match)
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

            # A NaN or infinite score makes the average non-finite; it has no
            # JSON form and cannot be gated, so it is left out like no value.
            if isinstance(value, float) and not math.isfinite(value):
                continue
            if value is not None:
                summary[template_name] = value

    for run in evaluation_runs:
        summaries.setdefault(run.id, {})

    return summaries


def get_evaluation_status_counts(evaluation_runs):
    """
    Count finished evaluations per run version, eval template and status, so a
    verdict can see evaluations that errored as well as those that completed.

    A completed evaluation can still hold no usable result, for example a score
    eval whose value was not a number. ``with_pass_fail`` and ``with_score``
    count the completed evaluations that hold a Pass/Fail result and a finite
    score, so the verdict can refuse a value averaged over only some of them.

    Returns {version: {template_name: {"completed": n, "failed": n,
    "with_pass_fail": n, "with_score": n}}}.
    """
    if not evaluation_runs:
        return {}

    rows = (
        Evaluation.objects.filter(
            ci_cd_result__evaluation_run__in=[run.id for run in evaluation_runs],
            status__in=[StatusChoices.COMPLETED, StatusChoices.FAILED],
        )
        .values(
            "ci_cd_result__evaluation_run__version", "eval_template__name", "status"
        )
        .annotate(
            count=Count("id"),
            with_pass_fail=Count("id", filter=Q(output_bool__isnull=False)),
            # Finite bounds: Postgres sorts NaN above every number, so these
            # also leave out NaN and both infinities.
            with_score=Count(
                "id",
                filter=Q(
                    output_float__gte=-sys.float_info.max,
                    output_float__lte=sys.float_info.max,
                ),
            ),
        )
        .order_by()
    )

    counts: dict[str, dict[str, dict[str, int]]] = {}
    for row in rows:
        template_counts = counts.setdefault(
            row["ci_cd_result__evaluation_run__version"], {}
        ).setdefault(
            row["eval_template__name"],
            {"completed": 0, "failed": 0, "with_pass_fail": 0, "with_score": 0},
        )
        template_counts[row["status"]] += row["count"]
        if row["status"] == StatusChoices.COMPLETED:
            template_counts["with_pass_fail"] += row["with_pass_fail"]
            template_counts["with_score"] += row["with_score"]
    return counts
