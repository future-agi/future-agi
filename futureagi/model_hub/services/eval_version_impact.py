"""Preview immutable scores and optionally score up to 20 stored outputs without writes."""

import json
import re
from copy import deepcopy
from typing import Any
from uuid import UUID

from django.db.models import Q

from accounts.authentication import ViewerReadOnly
from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRunItem
from model_hub.services.dataset_runs import run_label
from model_hub.services.eval_version_actions import version_action
from model_hub.services.eval_version_definition import (
    DEFINITION_FIELDS,
    definition_sha256,
    version_label,
)
from model_hub.services.eval_version_impact_sample import (
    MAX_PREVIEW_SAMPLE_SIZE,
    evaluate_impact_sample,
    resolve_sample_size,
)
from model_hub.services.evaluator_comparison_identity import comparison_keys
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.persisted_run_comparison import _bindings, _plan
from model_hub.services.result_row_order import in_dataset_order
from model_hub.services.results_catalog import (
    ResultsReadError,
    bounded_list,
    checked_runs,
    validate_evaluators,
)
from model_hub.services.results_grid import assessed_scores
from model_hub.services.results_root_causes import pinned_score_passes
from model_hub.utils import workspace_scope as _workspace_scope_mod
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_dataset_queryset,
)
from tfc.middleware.workspace_context import workspace_scope_is_empty


def _fallback_eval_picker_workspace_filter(request=None, field_name="workspace"):
    from tfc.utils.base_viewset import no_workspace_q, withholds_workspace_rows
    from tfc.utils.workspace_scope import empty_workspace_filter

    if workspace_scope_is_empty():
        return empty_workspace_filter()
    workspace = request_workspace(request)
    if workspace is None:
        if request is not None or withholds_workspace_rows():
            return no_workspace_q(request)
        return Q()
    return Q(**{field_name: workspace}) | Q(**{f"{field_name}__isnull": True})


eval_picker_workspace_filter = getattr(
    _workspace_scope_mod,
    "eval_picker_workspace_filter",
    _fallback_eval_picker_workspace_filter,
)


DIFF_FIELDS = (
    ("criteria", "instructions", "Rubric / prompt"),
    ("pass_threshold", "threshold", "Pass bar"),
    ("model", "judge_model", "Judge model"),
    ("prompt_messages", "prompt_messages", "Prompt messages"),
    ("output_type_normalized", "output_type", "Output type"),
    ("choice_scores", "choice_scores", "Choice scores"),
)
INCOMPLETE_DEFINITION = (
    "The run did not store a complete evaluation definition. "
    "No missing historical fields or new scores were inferred."
)
CHANGED_SINCE_RUN = (
    "The evaluator version this run used was edited or is no longer available. "
    "No missing historical fields or new scores were inferred."
)
CHANGED_DEFINITION = (
    "The scoring definition changed. Re-score to determine which rows flip; "
    "this preview did not run an evaluation."
)


def _shown(value):
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _changes(before, after):
    changes = [
        {
            "field": field,
            "label": label,
            "from": _shown(before[key]),
            "to": _shown(after[key]),
        }
        for key, field, label in DIFF_FIELDS
        if key in before and before[key] != after[key]
    ]
    if (
        "config_snapshot" in before
        and before["config_snapshot"] != after["config_snapshot"]
    ):
        # Configurations can contain credential references. Compare them for
        # equality but never expose arbitrary configuration payloads in a diff.
        changes.append(
            {
                "field": "configuration",
                "label": "Evaluation settings",
                "from": "Stored settings",
                "to": "Different target settings",
            }
        )
    return changes


def _target_version(template, selector, organization, workspace):
    lookup: dict[str, Any]
    if re.fullmatch(r"[vV]?[1-9][0-9]{0,8}", selector):
        lookup = {"version_number": int(selector.lstrip("vV"))}
    else:
        try:
            lookup = {"id": UUID(selector)}
        except (ValueError, TypeError, AttributeError) as exc:
            raise ResultsReadError("Version not found", 404) from exc
    version = EvalTemplateVersion._base_manager.filter(
        Q(organization_id=organization.id) | Q(organization__isnull=True),
        Q(workspace_id=workspace.id) | Q(workspace__isnull=True),
        eval_template=template,
        deleted=False,
        **lookup,
    ).first()
    if version is None:
        raise ResultsReadError("Version not found", 404)
    return version


def _population(run, plan, *, include_outputs=False):
    example_ids = sorted({example for example, _ in plan})
    examples = bounded_list(
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=run.dataset_version_id,
            example_id__in=example_ids,
            deleted=False,
        ).only("example_id", "metadata", "legacy_row", "created_at"),
        ("metadata",),
    )
    # The rows' numbers in the dataset, as the results name them.
    row_numbers = {
        str(example.example_id): place + 1
        for example, place in in_dataset_order(run.dataset_version_id, examples)
    }
    if set(row_numbers) != set(example_ids):
        raise ResultsReadError("Example not found in the immutable version", 404)
    fields = [
        "id",
        "run_id",
        "example_id",
        "trial_number",
        "status",
        "error",
        "score_refs",
    ]
    if include_outputs:
        fields.extend(["input", "expected", "output"])
    items = bounded_list(
        ExperimentRunItem.no_workspace_objects.filter(
            run=run,
            deleted=False,
        ).only(*fields),
        ("score_refs", "error"),
    )
    by_identity = {(str(item.example_id), item.trial_number): item for item in items}
    if not set(by_identity).issubset(plan):
        raise ResultsReadError("Recorded item is outside the pinned run plan")
    return row_numbers, by_identity


def _build_preview_runner(
    template, target, before, metric, dataset, organization, workspace
):
    """Build an in-memory StoredEvaluationRunner bound to ``target`` with zero writes."""
    from evaluations.constants import FUTUREAGI_EVAL_TYPES
    from model_hub.services.external_run_evaluations import StoredEvaluationRunner
    from model_hub.views.eval_runner import EvaluationRunner

    mapping = deepcopy((before.get("binding_config") or {}).get("mapping") or {})
    if not mapping:
        mapping = {"output": "output"}

    runner = StoredEvaluationRunner.__new__(StoredEvaluationRunner)
    EvaluationRunner.__init__(
        runner,
        metric.id,
        format_output=True,
        source="experiment",
        source_id=str(template.id),
        organization_id=organization.id,
        workspace_id=workspace.id if workspace else None,
        version_number=target.version_number,
        source_configs={"preview": "eval_version_impact", "version_id": str(target.id)},
    )
    runner.dataset = dataset
    runner._resolved_version = target
    template_config = deepcopy(template.config or {})
    template_config.update(deepcopy(target.config_snapshot or {}))
    runner.eval_template = EvalTemplate(
        id=template.id,
        name=template.name,
        owner=template.owner,
        eval_type=template.eval_type,
        template_type=template.template_type,
        organization=organization,
        workspace=workspace,
        config=template_config,
        criteria=target.criteria,
        model=target.model or template.model,
        output_type_normalized=target.output_type_normalized
        or template.output_type_normalized,
        pass_threshold=target.pass_threshold
        if target.pass_threshold is not None
        else template.pass_threshold,
        choice_scores=deepcopy(target.choice_scores)
        if target.choice_scores is not None
        else deepcopy(template.choice_scores),
        choices=deepcopy(template.choices),
        multi_choice=template.multi_choice,
        error_localizer_enabled=False,
    )
    runner.eval_template._state.adding = False
    runner.eval_template._state.db = dataset._state.db
    binding_config = deepcopy(before.get("binding_config") or {})
    binding_config["mapping"] = mapping
    runner.user_eval_metric = UserEvalMetric(
        id=metric.id,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        template=runner.eval_template,
        model=target.model or before.get("binding_model") or metric.model,
        config=binding_config,
        pinned_version=target,
        kb_id=metric.kb_id,
        error_localizer=False,
    )
    runner.futureagi_eval = (
        runner.eval_template.config.get("eval_type_id") in FUTUREAGI_EVAL_TYPES
    )
    runner._usage_run = f"preview:{target.id}"
    runner._pair = {
        "metric_id": str(metric.id),
        "evaluator_version_id": str(target.id),
    }
    return runner


def _default_stored_evaluator(
    template, target, before, metric, dataset, organization, workspace
):
    runner = _build_preview_runner(
        template, target, before, metric, dataset, organization, workspace
    )

    def _evaluate(*, item, identity, target_version, target_pin):
        try:
            return runner.evaluate(item)
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "value": None, "explanation": str(exc)}

    return _evaluate


def _referenced_definition(before, template, organization, workspace):
    """Resolve a native run's pinned reference to its definition, or None.

    The reference is trusted only while the same row still hashes to the pinned
    value. Edited, deleted, out-of-scope and foreign versions are all None, so
    the caller cannot tell them apart or learn whether a hash matched.
    """
    pinned_hash = before.get("definition_sha256")
    if not isinstance(pinned_hash, str):
        return None
    try:
        version_id = UUID(str(before.get("evaluator_version_id")))
    except (ValueError, TypeError, AttributeError):
        return None
    version = EvalTemplateVersion._base_manager.filter(
        Q(organization_id=organization.id) | Q(organization__isnull=True),
        Q(workspace_id=workspace.id) | Q(workspace__isnull=True),
        id=version_id,
        eval_template=template,
        deleted=False,
    ).first()
    if version is None or definition_sha256(version) != pinned_hash:
        return None
    return {field: getattr(version, field) for field in DEFINITION_FIELDS}


def _preview(
    template,
    target,
    run,
    key,
    bindings,
    organization,
    workspace,
    *,
    dataset=None,
    metric=None,
    sample_size=None,
    evaluator=None,
):
    before = bindings[key]
    changed_since_run = False
    if not all(field in before for field in DEFINITION_FIELDS) and before.get(
        "definition_sha256"
    ):
        recorded = _referenced_definition(before, template, organization, workspace)
        if recorded is None:
            changed_since_run = True
        else:
            before = {**before, **recorded}
    after = {field: getattr(target, field) for field in DEFINITION_FIELDS}
    complete_definition = all(field in before for field in DEFINITION_FIELDS)
    reusable = complete_definition and all(
        before[field] == after[field]
        for field in DEFINITION_FIELDS
        if field != "pass_threshold"
    )
    target_pin = {**before, **after}
    plan = _plan(run)
    row_numbers, items = _population(run, plan, include_outputs=sample_size is not None)
    sampled_result = None
    if sample_size is not None:
        active_evaluator = evaluator or _default_stored_evaluator(
            template, target, before, metric, dataset, organization, workspace
        )
        sampled_result = evaluate_impact_sample(
            plan=list(plan),
            items=items,
            example_ids=list(row_numbers),
            bindings=bindings,
            key=key,
            target_pin=target_pin,
            target_version=target,
            sample_size=sample_size,
            evaluator=active_evaluator,
            score_assessor=assessed_scores,
            score_passes=pinned_score_passes,
        )
        for score in sampled_result["sampled_scores"]:
            score["row_number"] = row_numbers[score["example_id"]]
        flipped = sorted(sampled_result["flips"], key=row_numbers.__getitem__)
        fail_to_pass = sampled_result["fail_to_pass"]
        pass_to_fail = sampled_result["pass_to_fail"]
        kept = sampled_result["kept"]
        uncomputed = sampled_result["uncomputed"]
        unassessed = sampled_result["unassessed"]
    else:
        flips = set()
        fail_to_pass = pass_to_fail = kept = uncomputed = unassessed = 0
        for identity in sorted(plan):
            item = items.get(identity)
            if item is None:
                unassessed += 1
                continue
            score = assessed_scores(item.score_refs, bindings)[key]
            if (
                item.status != "completed"
                or item.error is not None
                or score["status"] != "assessed"
            ):
                unassessed += 1
                continue
            if not reusable:
                uncomputed += 1
                continue
            old_pass = score["passed"]
            new_pass = pinned_score_passes(score["value"], target_pin)
            if old_pass is None or new_pass is None:
                uncomputed += 1
                continue
            kept += 1
            if old_pass != new_pass:
                flips.add(identity[0])
                fail_to_pass += int(new_pass)
                pass_to_fail += int(not new_pass)
        flipped = sorted(flips, key=row_numbers.__getitem__)
    message = None
    if sampled_result is not None:
        if uncomputed:
            message = (
                f"Computed new scores for {sampled_result['sampled_cells']} of "
                f"{sampled_result['sampled_cells'] + uncomputed} stored outputs "
                f"with v{target.version_number} (preview cap: {MAX_PREVIEW_SAMPLE_SIZE})."
            )
        elif unassessed:
            message = (
                "Only assessed scores were compared; "
                "missing or errored tries remain unknown."
            )
    elif changed_since_run:
        message = CHANGED_SINCE_RUN
    elif not complete_definition:
        message = INCOMPLETE_DEFINITION
    elif not reusable:
        message = CHANGED_DEFINITION
    elif uncomputed:
        message = "Some stored scores have no known pass/fail rule."
    elif unassessed:
        message = (
            "Only assessed scores were compared; "
            "missing or errored tries remain unknown."
        )
    source_version = version_label(before)
    judge_calls = None
    by_model = []
    if sampled_result is not None:
        evaluated_count = sampled_result["sampled_cells"]
        if template.eval_type == "llm":
            judge_calls = evaluated_count
            if evaluated_count > 0:
                by_model = [
                    {
                        "model": target.model or template.model,
                        "calls": evaluated_count,
                    }
                ]
        else:
            judge_calls = 0
    preview = {
        "template_id": str(template.id),
        "eval_key": comparison_keys(run)[key],
        "eval_name": template.name,
        "version": f"v{target.version_number}",
        "run_id": str(run.id),
        "run_label": run_label(run.ordinal) or "Run",
        "run_version": source_version,
        "changes": _changes(before, after),
        "would_flip": flipped,
        "would_flip_rows": [row_numbers[value] for value in flipped],
        "fail_to_pass": fail_to_pass,
        "pass_to_fail": pass_to_fail,
        "cells": len(plan),
        "kept": kept,
        # This is not a rerun plan. Unknown execution counts/prices are null,
        # not an invented zero or one-judge-per-cell estimate.
        "judge_calls": judge_calls,
        "by_model": by_model,
        "estimate_usd": None,
        "preview_complete": (
            (not uncomputed and not unassessed)
            if sampled_result is not None
            else (reusable and not uncomputed and not unassessed)
        ),
        "definition_complete": complete_definition,
        "uncomputed_cells": uncomputed,
        "unassessed_cells": unassessed,
        "preview_message": message,
    }
    if sampled_result is not None:
        preview["sampled_cells"] = sampled_result["sampled_cells"]
        preview["sample_limit"] = sampled_result["sample_limit"]
        preview["sampled_scores"] = sampled_result["sampled_scores"]
    if changed_since_run:
        preview["definition_reason"] = "definition_changed_since_run"
    return preview


def version_impact(
    request,
    template_id,
    selector,
    run_id,
    metric_id=None,
    *,
    sample_size=None,
    run_sample=False,
    evaluator=None,
):
    organization = request_organization(request)
    workspace = request_workspace(request)
    if (
        organization is None
        or workspace is None
        or workspace_scope_is_empty()
        or workspace.organization_id != organization.id
    ):
        raise ResultsReadError("Eval template not found", 404)
    # A sample runs the evaluator and is charged like any evaluation, so it needs
    # the same role. The preview of stored scores stays open to every reader.
    if (
        run_sample or sample_size is not None
    ) and not request.user.can_write_to_workspace(workspace):
        raise ViewerReadOnly("run an evaluation sample")
    template = EvalTemplate.no_workspace_objects.filter(
        (
            Q(organization=organization, owner="user")
            & eval_picker_workspace_filter(request)
        )
        | Q(owner="system", organization__isnull=True, workspace__isnull=True),
        id=template_id,
        deleted=False,
    ).first()
    if template is None:
        raise ResultsReadError("Eval template not found", 404)
    dataset = (
        scoped_dataset_queryset(request)
        .filter(
            dataset_versions__experiment_runs__id=run_id,
            dataset_versions__experiment_runs__deleted=False,
            dataset_versions__deleted=False,
        )
        .first()
    )
    if dataset is None:
        raise ResultsReadError("Run not found", 404)
    try:
        effective_sample = resolve_sample_size(sample_size, run_sample=run_sample)
    except ValueError as exc:
        raise ResultsReadError(str(exc), 400) from exc
    # Reuse Results' complete native/external provenance and bounded-read checks.
    run = checked_runs(dataset, [run_id])[0]
    target = _target_version(template, selector, organization, workspace)
    try:
        bindings = _bindings(run)
        keys = [
            key
            for key, pin in bindings.items()
            if pin.get("template_id") == str(template.id)
        ]
        if metric_id is not None:
            if str(metric_id) not in keys:
                raise ResultsReadError("Evaluation binding not found", 404)
            keys = [str(metric_id)]
        if not keys:
            label = run_label(run.ordinal) or "Run"
            raise ResultsReadError(f"{label} is not scored by {template.name}", 400)
        if len(keys) != 1:
            raise ResultsReadError("Run has multiple bindings for this evaluation")
        metric = validate_evaluators(dataset, [run])[keys[0]]
        preview = _preview(
            template,
            target,
            run,
            keys[0],
            bindings,
            organization,
            workspace,
            dataset=dataset,
            metric=metric,
            sample_size=effective_sample,
            evaluator=evaluator,
        )
        preview["version_action"] = version_action(
            run,
            bindings[keys[0]],
            metric,
            target,
        )
        return preview
    except RunWriteError as exc:
        raise ResultsReadError("Stored evaluation provenance is incomplete") from exc
