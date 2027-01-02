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


# What an evaluator says or runs. Changing one of these is an edit of the version
# itself, so it is saved as a new version even when a version was also picked.
_PROMPT = ("rule_prompt", "criteria", "system_prompt", "messages")
_INLINE_DEFINITION = (*_PROMPT, "code")
# Binding settings: kept on the binding, never a reason for a new version.
_BINDING_ONLY = frozenset(
    {
        "mapping",
        "pass_threshold",
        "pinned_version_id",
        "reason_column",
        "required_keys",
        "version_pin",
    }
)
_VERSION_COLUMNS = (
    "output_type_normalized",
    "pass_threshold",
    "choice_scores",
    "error_localizer_enabled",
    "eval_tags",
    "choices",
    "multi_choice",
)


def _messages(value):
    """A prompt's messages as (role, text) pairs, whatever else an editor adds."""
    if not isinstance(value, list):
        return []
    return [
        (message.get("role"), json.dumps(message.get("content")))
        for message in value
        if isinstance(message, dict) and message.get("content")
    ]


def _saved_messages(base, definition):
    """The forms one saved prompt takes: its own messages, or its text as one."""
    prompt = _saved_setting("rule_prompt", base, definition)
    return [
        _messages(base.get("messages")),
        _messages(getattr(definition, "prompt_messages", None)),
        _messages([{"role": "system", "content": prompt}]),
    ]


def _saved_setting(key, base, definition):
    """The value ``definition`` (a version, or the template's row) runs for ``key``."""
    if key in base:
        return base[key]
    if key in ("rule_prompt", "criteria"):
        return base.get("rule_prompt") or getattr(definition, "criteria", None)
    return getattr(definition, key, None)


def _same_setting(key, value, base, definition):
    if key == "messages":
        return _messages(value) in _saved_messages(base, definition)
    saved = _saved_setting(key, base, definition)
    if isinstance(value, str) and isinstance(saved, str):
        return value.strip() == saved.strip()
    # An unset setting and its empty form run the same.
    return value == saved or (not value and not saved)


def _definition_changed(settings, base, definition, *, runs_code, inline_only):
    # A code evaluator has no prompt; the editor sends an empty one with its code.
    unused = _PROMPT if runs_code else ("code",)
    return any(
        not _same_setting(key, value, base, definition)
        for key, value in settings.items()
        if key not in _BINDING_ONLY
        and key not in unused
        and (not inline_only or key in _INLINE_DEFINITION)
    )


def without_inline_definition(config):
    """``config`` without the prompt or code an earlier version left on the binding."""
    inner = (config or {}).get("config")
    if not isinstance(inner, dict) or not inner.keys() & set(_INLINE_DEFINITION):
        return config
    return {
        **config,
        "config": {k: v for k, v in inner.items() if k not in _INLINE_DEFINITION},
    }


def maybe_pin_new_version(
    eval_metric,
    request_data,
    user,
    organization,
    workspace,
    *,
    version_selected=False,
):
    """Create and pin a new EvalTemplateVersion if its definition actually changed.

    The binding's own version is the base: an edit is laid over it and compared
    with it, never with the template's current settings, so an edit of the
    mapping keeps the pin and a changed prompt keeps the rest of the version.
    With ``version_selected`` the request picked an existing version (already
    set on ``eval_metric``); that version is kept as it is unless the request
    also carries a changed prompt or code.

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
    base_version = eval_metric.pinned_version
    if base_version is not None and base_version.deleted:
        base_version = None
    definition = base_version or tpl
    base = dict(
        (base_version.config_snapshot if base_version is not None else tpl.config) or {}
    )
    req_config = request_data.get("config") or {}
    inner_config = req_config.get("config") or {}
    run_config = req_config.get("run_config") or {}
    mapping = req_config.get("mapping") or (eval_metric.config or {}).get("mapping", {})
    requested_model = request_data.get("model")
    resolved_model = requested_model or eval_metric.model or tpl.model or ""
    weight_overrides = request_data.get("composite_weight_overrides")

    settings = {**inner_config, **run_config}
    # The binding stores its own model, so only a model the request changes counts.
    # How a version was checked is not an edit of it either.
    for key in ("model", *VERSION_CHECK_KEYS):
        settings.pop(key, None)
    if base_version is None and not version_selected:
        # A binding that follows the template pins the settings it is given.
        changed = bool(settings) or weight_overrides is not None
    else:
        changed = (
            _definition_changed(
                settings,
                base,
                definition,
                runs_code=base.get("eval_type_id") == "CustomCodeEval",
                inline_only=version_selected,
            )
            or (
                not version_selected
                and bool(requested_model)
                and requested_model != eval_metric.model
            )
            or (
                weight_overrides is not None
                and weight_overrides != base.get("composite_weight_overrides")
            )
        )
    if not changed:
        return None

    # Build snapshot: base version → FE config → run_config → top-level fields
    snap = {**base, **inner_config, **run_config}
    snap["model"] = resolved_model
    # The base version, and the editor that sends its whole snapshot back, say how
    # that version was checked: this one was not.
    for key in VERSION_CHECK_KEYS:
        snap.pop(key, None)
    if weight_overrides is not None:
        snap["composite_weight_overrides"] = weight_overrides

    rule_prompt = inner_config.get("rule_prompt")
    criteria = rule_prompt or inner_config.get("criteria") or definition.criteria or ""
    if rule_prompt:
        snap["messages"] = [{"role": "system", "content": rule_prompt}]

    sync_required_keys_from_prompt(snap, mapping=mapping)

    # Dedup: skip if the full canonical snapshot matches the pinned version.
    # Sorting keys ensures stable comparison regardless of insertion order.
    if base_version is not None and _dedup_json(snap) == _dedup_json(
        base_version.config_snapshot
    ):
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
            # The rest of the edited version, not the template's current values.
            **{
                name: value
                for name in _VERSION_COLUMNS
                if base_version is not None
                and (value := getattr(base_version, name, None)) is not None
            },
        )
    eval_metric.pinned_version = ver
