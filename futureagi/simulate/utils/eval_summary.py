from collections import Counter
from collections.abc import Container
from typing import Any

import numpy as np

from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.utils.eval_template_visibility import visible_eval_template_ids
from simulate.models import AgentVersion, CallExecution, SimulateEvalConfig
from simulate.selectors.runs import user_executions


def iter_live_eval_outputs(eval_outputs, eval_configs: Container[str]):
    """Yield the (eval_id, eval_data) pairs whose id is in ``eval_configs``.

    ``eval_outputs`` (JSONB on ``SimulateCallExecution``) is a snapshot and is
    not pruned when an eval config is soft-deleted, so its keys can outlive the
    config. Liveness is the caller's definition, not this function's: pass a
    live-only map/set to filter to still-live configs, or a map that also
    includes soft-deleted ones to keep their rows too -- the call-details view
    deliberately does the latter (TH-8045) so a removed eval's verdict still
    surfaces, marked ``removed``. Membership is tested with ``in``, so pass a
    set/dict (not a list) to keep it O(1) per key.
    """
    if not isinstance(eval_outputs, dict):
        return
    for eval_id, eval_data in eval_outputs.items():
        # Harness-native checks are already-computed execution evidence and do
        # not necessarily have a reusable EvalTemplate/SimulateEvalConfig. They
        # remain live by source marker; template-backed harness judgements use a
        # normal config ID and pass the membership check below.
        is_harness_result = (
            isinstance(eval_data, dict) and eval_data.get("source") == "harness"
        )
        if str(eval_id) in eval_configs or is_harness_result:
            yield eval_id, eval_data


# Maps EvalTemplate.output_type_normalized to the runtime output_type string
# the KPI aggregation pipeline keys off. Errored evals carry this so the SQL
# still emits a zero row instead of dropping the metric.
def derive_kpi_output_type(eval_template):
    mapping = {
        "pass_fail": "Pass/Fail",
        "percentage": "score",
        "deterministic": "choices",
    }
    return mapping.get(getattr(eval_template, "output_type_normalized", None), "score")


def _get_eval_config_for_agent_version(agent_version):
    return SimulateEvalConfig.objects.filter(
        run_test__agent_definition=agent_version.agent_definition,
        run_test__organization=agent_version.organization,
    ).select_related("eval_template")


def _get_readable_eval_configs_for_agent_version(
    agent_version: AgentVersion,
    *,
    workspace: Workspace | None,
    user: User | None,
) -> list[SimulateEvalConfig]:
    """The version's live eval configs whose template ``user`` may read.

    The same template scope as the run grid: built-in templates, the templates
    of ``workspace`` (soft-deleted ones included) and the organization's legacy
    no-workspace templates on the default workspace, or on any workspace for an
    Admin/Owner. With no workspace, an Admin/Owner reads every template of the
    organization and anyone else reads the built-in ones only.
    """
    eval_configs = list(_get_eval_config_for_agent_version(agent_version))
    if not eval_configs:
        return []
    has_global_access = False
    if user is not None:
        organization = agent_version.organization
        has_global_access = bool(user.has_global_workspace_access(organization))
    visible_template_ids = visible_eval_template_ids(
        [config.eval_template_id for config in eval_configs],
        agent_version.organization_id,
        workspace,
        has_global_workspace_access=has_global_access,
        include_deleted=True,
        include_legacy_org_level=True,
    )
    return [
        config
        for config in eval_configs
        if str(config.eval_template_id) in visible_template_ids
    ]


def _get_eval_configs_with_template(run_test, *scope):
    """Get eval configs with related eval template, limited by any ``scope`` filters"""
    return SimulateEvalConfig.objects.filter(*scope, run_test=run_test).select_related(
        "eval_template"
    )


def _get_completed_call_executions_for_agent_version(agent_version):
    """Get completed call executions with eval outputs"""
    return CallExecution.objects.filter(
        agent_version=agent_version, status="completed", eval_outputs__isnull=False
    ).exclude(eval_outputs={})


def _get_completed_call_executions(run_test, execution_id):
    """Get completed call executions with eval outputs"""
    base_query = {
        "test_execution__in": user_executions().filter(run_test=run_test),
        "status": "completed",
        "eval_outputs__isnull": False,
    }

    if execution_id is not None:
        base_query["test_execution"] = execution_id

    return CallExecution.objects.filter(**base_query).exclude(eval_outputs={})


def _build_template_statistics(eval_configs, call_executions):
    """Build statistics grouped by template.

    Every binding's figures come from one read over ``call_executions``, graded
    by the run-results read model, so the summary counts what run results count.
    """
    from simulate.services.eval_analytics import binding_figures
    from simulate.services.run_results_v3_scoring import resolve_eval_scoring_spec

    eval_configs = list(eval_configs)
    figures = binding_figures(
        call_executions,
        [
            (str(eval_config.id), eval_config, resolve_eval_scoring_spec(eval_config))
            for eval_config in eval_configs
        ],
        scores=True,
        labels=True,
    )
    template_stats: dict[str, dict[str, Any]] = {}
    for eval_config, figure in zip(eval_configs, figures, strict=True):
        template = eval_config.eval_template
        stats = template_stats.setdefault(
            str(template.id), {"template": template, "configs": [], "figures": []}
        )
        stats["configs"].append(_calculate_config_stats(eval_config, figure))
        stats["figures"].append(figure)

    return template_stats


def _calculate_final_template_summaries(template_stats):
    """Calculate final template summaries from statistics"""
    return [
        _calculate_template_summary(
            stats_data["template"], stats_data["configs"], stats_data["figures"]
        )
        for stats_data in template_stats.values()
    ]


def _calculate_config_stats(eval_config, figure):
    """Calculate statistics for a single evaluation config.

    The family comes from the config's template, never from a stored value, so
    a stored output type the summary does not name never fails it. A binding
    with nothing graded reports no rate or average rather than zero.
    """
    from simulate.services.eval_analytics import summary_family

    family = summary_family(eval_config.eval_template)
    if family == "Pass/Fail":
        return _calculate_pass_fail_stats(eval_config, figure)
    if family == "choices":
        return _calculate_choices_stats(eval_config, figure)
    return _calculate_score_stats(eval_config, figure)


NOT_APPLICABLE_OUTPUT = "Not applicable"
INCONCLUSIVE_OUTPUT = "Inconclusive"
# Results that are neither a pass nor a fail, so no pass rate counts them.
UNSCORED_OUTPUTS = frozenset({NOT_APPLICABLE_OUTPUT, INCONCLUSIVE_OUTPUT})


def _share(count, total):
    """``count`` as a percentage of ``total``, or None when nothing is counted."""
    return round(count / total * 100, 2) if total else None


def _percent(mean):
    return round(mean * 100, 2) if mean is not None else None


def _calculate_pass_fail_stats(eval_config, figure):
    """Pass/Fail statistics over the cells run results give a verdict.

    "Not applicable" and "Inconclusive" cells are counted on their own and are
    neither a pass nor a fail.
    """
    total_cells = figure.passed + figure.failed
    return {
        "name": eval_config.name,
        "id": str(eval_config.id),
        "total_cells": total_cells,
        "output": {
            "pass": _share(figure.passed, total_cells),
            "fail": _share(figure.failed, total_cells),
            "pass_count": figure.passed,
            "fail_count": figure.failed,
            "not_applicable_count": figure.not_applicable,
            "inconclusive_count": figure.inconclusive,
        },
    }


def _calculate_score_stats(eval_config, figure):
    """Score statistics with percentiles over the graded cells.

    Each cell's score is the one run results give it, with the binding's
    threshold and reversal applied.
    """
    return {
        "name": eval_config.name,
        "id": str(eval_config.id),
        "total_cells": figure.graded,
        "output": _calculate_percentiles([score * 100 for score in figure.scores]),
        "avg_score": _percent(figure.mean),
    }


def _calculate_choices_stats(eval_config, figure):
    """Label shares over the measured cells that hold a label.

    A label counts at most once per cell, so no share exceeds 100.
    """
    total_cells = figure.labelled
    return {
        "name": eval_config.name,
        "id": str(eval_config.id),
        "total_cells": total_cells,
        "output": {
            label: _share(count, total_cells)
            for label, count in figure.label_cells.items()
        },
        "avg_score": _percent(figure.mean),
    }


def _calculate_percentiles(values):
    """Calculate percentile distribution using numpy"""
    if not values:
        return {}

    return {
        "p5": round(np.percentile(values, 5), 2),
        "p10": round(np.percentile(values, 10), 2),
        "p20": round(np.percentile(values, 20), 2),
        "p30": round(np.percentile(values, 30), 2),
        "p40": round(np.percentile(values, 40), 2),
        "p50": round(np.percentile(values, 50), 2),
        "p60": round(np.percentile(values, 60), 2),
        "p70": round(np.percentile(values, 70), 2),
        "p80": round(np.percentile(values, 80), 2),
        "p90": round(np.percentile(values, 90), 2),
        "p95": round(np.percentile(values, 95), 2),
        "p100": round(np.percentile(values, 100), 2),
    }


def _calculate_template_summary(template, config_stats, figures):
    """Calculate overall template summary across all configs.

    The totals pool the bindings' unrounded counts and sums, weighted by the
    cells each binding grades (or labels), and are null when nothing is.
    """
    from simulate.services.eval_analytics import summary_family

    output_type = summary_family(template)
    result = {
        "name": template.name,
        "id": str(template.id),
        "output_type": output_type,
        "result": config_stats,
    }

    if output_type == "Pass/Fail":
        result["total_pass_rate"] = _share(
            sum(figure.passed for figure in figures),
            sum(figure.passed + figure.failed for figure in figures),
        )
    elif output_type == "score":
        graded = sum(figure.graded for figure in figures)
        score_sum = sum(figure.score_sum or 0.0 for figure in figures)
        result["total_avg"] = round(score_sum / graded * 100, 2) if graded else None
    else:
        labelled = sum(figure.labelled for figure in figures)
        label_cells: Counter[str] = Counter()
        for figure in figures:
            label_cells.update(figure.label_cells)
        result["total_choices_avg"] = (
            {label: _share(count, labelled) for label, count in label_cells.items()}
            if labelled
            else None
        )

    return result
