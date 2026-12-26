"""Service for eval version pinning on dataset bindings.

Handles snapshot building, dedup, and atomic version creation
so the view stays thin.
"""

import json

from django.db import transaction

from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    VERSION_CHECK_KEYS,
    save_row_as_first_version,
)
from model_hub.utils.eval_prompt_variables import sync_required_keys_from_prompt
from model_hub.utils.prompt_migration import config_to_prompt_messages


def _dedup_json(snapshot):
    """Canonical snapshot text for the unchanged-edit check.

    A composite version records an empty jury as ``"jury": None``; this check
    runs only when no jury is live, so that marker and its absence (a version
    saved before juries were versioned) compare equal.
    """
    # A version's check records are not part of what it judges by.
    canonical = {
        key: value
        for key, value in (snapshot or {}).items()
        if key not in VERSION_CHECK_KEYS
    }
    if canonical.get("jury") is None:
        canonical.pop("jury", None)
    return json.dumps(canonical, sort_keys=True, default=str)


def maybe_pin_new_version(eval_metric, request_data, user, organization, workspace):
    """Create and pin a new EvalTemplateVersion if config actually changed.

    Mutates eval_metric.pinned_version in place. The caller is responsible
    for persisting eval_metric via save().
    """
    from model_hub.models.choices import OwnerChoices

    # Jury definitions are versioned in the composite editor, not on mapping edits.
    if eval_metric.template.template_type == "composite" and (
        (eval_metric.template.config or {}).get("jury")
        or (getattr(eval_metric.pinned_version, "config_snapshot", None) or {}).get(
            "jury"
        )
    ):
        return None

    has_config_changes = bool(
        request_data.get("config")
        or request_data.get("composite_weight_overrides") is not None
    )
    if not has_config_changes:
        return None
    if eval_metric.template.owner != OwnerChoices.USER.value:
        return None

    tpl = eval_metric.template
    req_config = request_data.get("config") or {}
    inner_config = req_config.get("config", {})
    run_config = req_config.get("run_config", {})
    mapping = req_config.get("mapping") or (eval_metric.config or {}).get("mapping", {})
    resolved_model = request_data.get("model") or eval_metric.model or tpl.model or ""

    # Build snapshot: template base → FE config → run_config → top-level fields
    snap = dict(tpl.config or {})
    if inner_config:
        snap.update(inner_config)
    if run_config:
        snap.update(run_config)
    snap["model"] = resolved_model
    # The editor sends the picked version's whole snapshot, with how that version
    # was checked: this one was not.
    for key in VERSION_CHECK_KEYS:
        snap.pop(key, None)

    weight_overrides = request_data.get("composite_weight_overrides")
    if weight_overrides is not None:
        snap["composite_weight_overrides"] = weight_overrides

    rule_prompt = inner_config.get("rule_prompt")
    criteria = rule_prompt or tpl.criteria or ""
    if rule_prompt:
        snap["messages"] = [{"role": "system", "content": rule_prompt}]

    sync_required_keys_from_prompt(snap, mapping=mapping)

    # Dedup: skip if the full canonical snapshot matches the pinned version.
    # Sorting keys ensures stable comparison regardless of insertion order.
    current_pinned = eval_metric.pinned_version
    if current_pinned:
        new_snap_json = _dedup_json(snap)
        old_snap_json = _dedup_json(current_pinned.config_snapshot)
        if new_snap_json == old_snap_json:
            return None

    prompt_messages = config_to_prompt_messages(
        snap,
        criteria=criteria,
        eval_type_id=snap.get("eval_type_id"),
    )

    with transaction.atomic():
        tpl = EvalTemplate.no_workspace_objects.select_for_update().get(pk=tpl.pk)
        live = EvalTemplateVersion.objects.filter(eval_template=tpl, deleted=False)
        if live.exists():
            if not live.filter(is_default=True).exists():
                current = EvalTemplateVersion.objects.get_default(tpl)
                EvalTemplateVersion.objects.filter(pk=current.pk).update(
                    is_default=True
                )
            column_is_default = False
        elif tpl.template_type == COMPOSITE:
            column_is_default = True
        else:
            save_row_as_first_version(tpl, user=user)
            column_is_default = False

        ver = EvalTemplateVersion.objects.create_version(
            eval_template=tpl,
            prompt_messages=prompt_messages,
            config_snapshot=snap,
            criteria=criteria,
            model=resolved_model,
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=column_is_default,
        )
    eval_metric.pinned_version = ver
