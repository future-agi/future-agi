"""Read-only gate evaluation for evaluate-pipeline runs.

Everything here only reads. Resolving a project or a version, checking that a
gate's eval template has results, and computing a verdict never create,
update or enqueue anything, so a CI job may poll the verdict route freely.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from django.db.models import Count, Q

from model_hub.models.evaluation import Evaluation, StatusChoices
from tracer.models.eval_ci_cd import EvaluationRun
from tracer.models.project import Project

# Score templates summarise as an average x 100 and Pass/Fail templates as a
# pass rate x 100, so both share the 0-100 scale gates are written on.
# Choices templates summarise as a per-choice breakdown, which has no single
# number to gate on.
NUMERIC_OUTPUT_TYPES = ("score", "Pass/Fail")

# Summary values are floats computed in the database (avg x 100), so 0.29
# becomes 28.999999999999996. Rounding before comparing keeps a gate on 29
# from failing on float noise.
SCORE_DECIMALS = 6

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_INCONCLUSIVE = "inconclusive"

REASON_MET = "met"
REASON_BELOW_MIN = "below_min"
REASON_DROP_EXCEEDS_MAX = "drop_exceeds_max"
REASON_BELOW_MIN_AND_DROP_EXCEEDS_MAX = "below_min_and_drop_exceeds_max"
REASON_CANDIDATE_MISSING_RESULT = "candidate_missing_result"
REASON_CANDIDATE_ZERO_SAMPLES = "candidate_zero_samples"
REASON_BASELINE_REQUIRED = "baseline_required"
REASON_BASELINE_MISSING_RESULT = "baseline_missing_result"
REASON_BASELINE_ZERO_SAMPLES = "baseline_zero_samples"


def workspace_scope_q(organization, workspace):
    """The rows of ``organization`` that ``workspace`` may read.

    This mirrors ``BaseModelManager``: the default workspace also sees the
    org's legacy rows (another default workspace of the org, or no workspace
    at all); any other workspace sees only its own rows. It is spelled out
    here instead of relying on the thread-local context, so the tenant scope
    of the verdict route does not depend on middleware ordering.
    """
    scope = Q(organization=organization)
    if workspace is None:
        return scope
    if getattr(workspace, "is_default", False):
        return scope & (
            Q(workspace=workspace)
            | Q(
                workspace__is_default=True,
                workspace__organization_id=workspace.organization_id,
            )
            | Q(workspace__isnull=True)
        )
    return scope & Q(workspace=workspace)


def resolve_project(project_name, organization, workspace):
    """The caller's evaluate-pipeline project, or None.

    Only observe projects take evaluate-pipeline runs, so the lookup matches
    the one ``CICDJobSerializer`` makes when a run is created.
    """
    if organization is None:
        return None
    return (
        Project.no_workspace_objects.filter(
            workspace_scope_q(organization, workspace),
            name=project_name,
            trace_type="observe",
        )
        .order_by("-updated_at")
        .first()
    )


def resolve_run(project, version):
    """The evaluation run of ``version`` in ``project``, or None."""
    return (
        EvaluationRun.no_workspace_objects.filter(
            project=project, organization_id=project.organization_id, version=version
        )
        .select_related("project")
        .first()
    )


# Results of a soft-deleted eval template are left out everywhere the verdict reads, because the score
# summaries it gates on (get_evaluation_runs_summaries) read templates through a manager that hides
# deleted rows. The output-type check and the sample counts must cover exactly the results that are scored.
LIVE_TEMPLATE = {"eval_template__deleted": False}


def _project_evaluations(project):
    return Evaluation.no_workspace_objects.filter(
        ci_cd_result__evaluation_run__project=project,
        ci_cd_result__evaluation_run__deleted=False,
        ci_cd_result__deleted=False,
        **LIVE_TEMPLATE,
    )


def template_output_rows(project, template_names):
    """One row per distinct (template name, template config) with results in ``project``.

    ``order_by()`` clears ``Evaluation.Meta.ordering`` (``-created_at``): an ordering column is added to the
    SELECT DISTINCT, which would make it one row per evaluation instead of one per template.
    """
    return (
        _project_evaluations(project)
        .filter(eval_template__name__in=set(template_names))
        .values("eval_template__name", "eval_template__config")
        .order_by()
        .distinct()
    )


def project_template_output_types(project, template_names):
    """Map each template name with results in ``project`` to its output type.

    A name missing from the map has no evaluation recorded in any run of the
    project.
    """
    rows = template_output_rows(project, template_names)
    return merge_output_types(
        (
            row["eval_template__name"],
            (row["eval_template__config"] or {}).get("output", "score"),
        )
        for row in rows
    )


def merge_output_types(
    pairs: Iterable[tuple[str, str]],
) -> dict[str, str | None]:
    """``{name: output_type}`` from ``(name, output_type)`` pairs, in any order.

    Two templates may share a name (an org template and a system one). A name
    keeps an output type only when every template behind it has that type;
    otherwise it maps to ``None``, which no gate accepts.
    """
    seen: dict[str, set[str]] = {}
    for name, output_type in pairs:
        seen.setdefault(name, set()).add(output_type)
    return {
        name: next(iter(types)) if len(types) == 1 else None
        for name, types in seen.items()
    }


def run_sample_counts(runs, template_names):
    """``{(run_id, template_name): (rows, completed_rows)}`` for ``runs``."""
    rows = (
        Evaluation.no_workspace_objects.filter(
            ci_cd_result__evaluation_run__in=[run.id for run in runs],
            ci_cd_result__deleted=False,
            eval_template__name__in=set(template_names),
            **LIVE_TEMPLATE,
        )
        .values("ci_cd_result__evaluation_run_id", "eval_template__name")
        .annotate(
            total=Count("id"),
            completed=Count("id", filter=Q(status=StatusChoices.COMPLETED)),
        )
    )
    return {
        (row["ci_cd_result__evaluation_run_id"], row["eval_template__name"]): (
            row["total"],
            row["completed"],
        )
        for row in rows
    }


@dataclass(frozen=True)
class _Side:
    """One version's result for one template."""

    value: float | None
    reason: str | None  # why there is no usable value


def _side(run, template_name, summaries, counts, missing_reason, zero_reason):
    total, completed = counts.get((run.id, template_name), (0, 0))
    if total == 0:
        return _Side(None, missing_reason)
    value = summaries.get(run.version, {}).get(template_name)
    if completed == 0 or value is None:
        return _Side(None, zero_reason)
    return _Side(round(float(value), SCORE_DECIMALS), None)


def evaluate_gate(gate, candidate_side, baseline_side, baseline_given):
    """The result of one gate.

    A gate passes when the candidate is at least ``min`` (if set) and at
    least ``baseline - max_drop`` (if set). It is inconclusive, never passed,
    when a value it needs is missing. A ``min`` the candidate misses fails
    the gate even when the ``max_drop`` side is inconclusive, because no
    baseline can make that gate pass.
    """
    minimum = gate.get("min")
    max_drop = gate.get("max_drop")
    candidate = candidate_side.value
    baseline = baseline_side.value if baseline_side else None
    delta = (
        round(candidate - baseline, SCORE_DECIMALS)
        if candidate is not None and baseline is not None
        else None
    )
    result = {
        "eval_template": gate["eval_template"],
        "candidate": candidate,
        "baseline": baseline,
        "delta": delta,
        "min": minimum,
        "max_drop": max_drop,
        "passed": None,
        "reason": None,
    }

    if candidate is None:
        result["reason"] = candidate_side.reason
        return result

    below_min = minimum is not None and candidate < minimum
    drop_reason = None
    exceeds_drop = False
    if max_drop is not None:
        if not baseline_given:
            drop_reason = REASON_BASELINE_REQUIRED
        elif baseline is None:
            drop_reason = baseline_side.reason
        else:
            exceeds_drop = candidate < round(baseline - max_drop, SCORE_DECIMALS)

    if below_min and exceeds_drop:
        result.update(passed=False, reason=REASON_BELOW_MIN_AND_DROP_EXCEEDS_MAX)
    elif below_min:
        result.update(passed=False, reason=REASON_BELOW_MIN)
    elif exceeds_drop:
        result.update(passed=False, reason=REASON_DROP_EXCEEDS_MAX)
    elif drop_reason is not None:
        result["reason"] = drop_reason
    else:
        result.update(passed=True, reason=REASON_MET)
    return result


def overall_verdict(gate_results):
    """``fail`` if any gate failed, else ``inconclusive`` if any gate was
    inconclusive, else ``pass``."""
    if any(gate["passed"] is False for gate in gate_results):
        return VERDICT_FAIL
    if any(gate["passed"] is None for gate in gate_results):
        return VERDICT_INCONCLUSIVE
    return VERDICT_PASS


def compute_gates(gates, candidate_run, baseline_run, summaries, counts):
    """Gate results in request order."""
    results = []
    for gate in gates:
        name = gate["eval_template"]
        candidate_side = _side(
            candidate_run,
            name,
            summaries,
            counts,
            REASON_CANDIDATE_MISSING_RESULT,
            REASON_CANDIDATE_ZERO_SAMPLES,
        )
        baseline_side = (
            _side(
                baseline_run,
                name,
                summaries,
                counts,
                REASON_BASELINE_MISSING_RESULT,
                REASON_BASELINE_ZERO_SAMPLES,
            )
            if baseline_run is not None
            else None
        )
        results.append(
            evaluate_gate(gate, candidate_side, baseline_side, baseline_run is not None)
        )
    return results
