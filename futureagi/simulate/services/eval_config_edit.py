"""Edit one eval config of a run test in place.

The run-test page's ``eval-configs/{id}/update/`` and the environments API's
``PATCH evaluations/{id}/`` both go through here, so a change is checked and
applied one way. Nothing here grades anything; each caller words its own
answer to a refusal.
"""

import uuid
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import Q

from model_hub.models.eval_groups import EvalGroup
from model_hub.models.evals_metric import EvalTemplate
from model_hub.services.knowledge_base_scope import KnowledgeBaseUnavailable
from model_hub.utils.eval_knowledge_base import (
    resolve_eval_knowledge_base,
    validate_eval_config_knowledge_bases,
)
from model_hub.utils.eval_template_visibility import visible_eval_template_q
from model_hub.utils.function_eval_params import normalize_eval_runtime_config
from simulate.models import SimulateEvalConfig
from simulate.services.harness_evals import regrade_mapping
from tfc.utils.tenant_scope import scope_to_accessible_workspace

# Machine-readable code returned with 409 when editing or re-running a harness result column.
HARNESS_RESULT_COLUMN = "harness_result_column"

# Deterministic PK namespace used by harness ingestion; checked as an O(1) read-time
# belt alongside the persisted ``harness_managed`` flag before backfill completes.
_HARNESS_EVAL_NAMESPACE = uuid.UUID("754ea237-3306-4c91-a718-c3e1c304689c")


class EvalConfigEditRefused(Exception):
    """The change can't be applied as asked. Nothing was saved."""


def has_own_mapping(eval_config) -> bool:
    """Whether the config maps inputs of its own.

    A mapping that is not a dict reads as empty, the way ``regrade_mapping``
    reads it.
    """
    mapping = eval_config.mapping
    return isinstance(mapping, dict) and bool(mapping)


def is_harness_managed(eval_config) -> bool:
    """Whether the harness owns this result column.

    Checks the persisted ``harness_managed`` flag first, then falls back to the
    O(1) deterministic UUID5 primary key derived by harness ingestion so rows
    written mid-deploy before backfill finishes are still protected without
    extra database queries.
    """
    if bool(getattr(eval_config, "harness_managed", False)):
        return True
    name = getattr(eval_config, "name", None)
    config_id = getattr(eval_config, "id", None)
    run_test_id = getattr(eval_config, "run_test_id", None)
    eval_template_id = getattr(eval_config, "eval_template_id", None)
    if not (name and config_id and run_test_id and eval_template_id):
        return False
    expected_id = uuid.uuid5(
        _HARNESS_EVAL_NAMESPACE,
        f"{run_test_id}:{eval_template_id}:{name}",
    )
    return bool(config_id == expected_id)


def harness_column_refusal(
    eval_config, *, harness_run: bool = False, bare_rerun: bool = False
) -> str | None:
    """The refusal for editing or re-running a harness-managed result column, or None.

    Later harness runs write into a harness-managed column by its fixed id, so
    neither edit route may change it.

    ``bare_rerun`` is a request that changes no field and only grades the
    column again. On a hosted harness run, the platform can grade a built-in
    suite column (it has a ``regrade_mapping``), so that request is let
    through; any other harness-managed column is refused.
    """
    if not is_harness_managed(eval_config):
        return None
    name = eval_config.name or "This evaluation"
    if not bare_rerun:
        return f"{name} is set by the harness and can't be edited here."
    if harness_run and regrade_mapping(eval_config) is not None:
        return None
    if harness_run:
        return (
            f"{name} is set by the harness and can't be re-run here. "
            'Use "Re-run evals" on the run to grade again the evals the platform can.'
        )
    return f"{name} is set by the harness and can't be re-run here."


def keeps_own_mapping(name: str):
    """A ``before_save`` for ``update_eval_config`` that refuses an edit leaving no mapping of its own.

    ``name`` is taken before the edit, so a rename sent in the same body
    doesn't change the words.
    """

    def refuse_without_mapping(edited):
        if not has_own_mapping(edited):
            raise EvalConfigEditRefused(f"{name} needs at least one input mapped")

    return refuse_without_mapping


def visible_eval_template_query(user_organization: Any, workspace: Any) -> Q:
    """Templates visible from the active workspace plus built-in system templates.

    Built-in templates (``owner="system"``, no organization, no workspace) are
    visible everywhere. With no organization, no workspace, or a workspace of
    another organization, only built-in templates are visible. Otherwise the
    caller's workspace templates are visible, and the default workspace also
    sees legacy organization-level rows (``workspace=None``).
    """
    organization_id = getattr(
        user_organization,
        "pk",
        getattr(user_organization, "id", user_organization),
    )
    return visible_eval_template_q(organization_id or None, workspace)


def unknown_eval_group_ids(eval_group_ids, user_organization, workspace):
    """The ids among ``eval_group_ids`` that name neither a sample eval group
    nor one of ``user_organization``'s eval groups visible from ``workspace``.

    Empty values are ignored. Another organization's group is reported like an
    id that does not exist.
    """
    wanted = {str(group_id) for group_id in eval_group_ids if group_id}
    if not wanted:
        return set()
    workspace_groups = scope_to_accessible_workspace(
        EvalGroup.no_workspace_objects.all(), user_organization, workspace
    )
    found = EvalGroup.no_workspace_objects.filter(id__in=wanted).filter(
        Q(is_sample=True) | Q(pk__in=workspace_groups.values("pk"))
    )
    return wanted - {str(group_id) for group_id in found.values_list("id", flat=True)}


def resolve_eval_templates(
    evaluations_config: Any,
    user_organization: Any,
    workspace: Any,
) -> dict[str, EvalTemplate] | None:
    """Map each ``template_id`` in ``evaluations_config`` to its visible template.

    Only non-deleted templates from ``visible_eval_template_query`` resolve.
    Returns ``None`` when any id is unknown, malformed, deleted, or outside
    that scope, so the caller can answer before writing anything.
    """
    if not evaluations_config:
        return {}
    try:
        template_ids = {
            str(uuid.UUID(str(eval_config_data["template_id"])))
            for eval_config_data in evaluations_config
            if eval_config_data.get("template_id")
        }
    except (ValueError, TypeError, AttributeError):
        return None
    if not template_ids:
        return {}

    try:
        templates = {
            str(template.id): template
            for template in EvalTemplate.no_workspace_objects.filter(
                visible_eval_template_query(user_organization, workspace),
                id__in=template_ids,
                deleted=False,
            )
        }
    except (ValueError, ValidationError):
        return None
    if set(templates) != template_ids:
        return None
    return templates


def visible_eval_group_query(user_organization, workspace):
    """Eval groups of the active workspace plus the sample groups.

    The scope the eval group apply and detail views read a group by. Sample
    groups are shared with every organization. With no workspace, the
    organization's groups saved without a workspace are the ones it owns.
    """
    return Q(organization=user_organization, workspace=workspace) | Q(is_sample=True)


def resolve_eval_groups(evaluations_config, user_organization, workspace):
    """Map each ``eval_group`` id in ``evaluations_config`` to its group.

    Only non-deleted groups from ``visible_eval_group_query`` resolve. Returns
    ``None`` when any id is unknown or outside that scope, so the caller can
    answer before writing anything.
    """
    group_ids = {
        str(eval_config_data["eval_group"])
        for eval_config_data in evaluations_config
        if eval_config_data.get("eval_group")
    }
    if not group_ids:
        return {}

    groups = {
        str(group.id): group
        for group in EvalGroup.no_workspace_objects.filter(
            visible_eval_group_query(user_organization, workspace),
            id__in=group_ids,
            deleted=False,
        )
    }
    if set(groups) != group_ids:
        return None
    return groups


_KEPT_CONFIG_KEYS = ("required", "pass_threshold", "version_pin", "pinned_version_id")


def _kept_settings(config: dict[str, Any]) -> dict[str, Any]:
    return {key: config[key] for key in _KEPT_CONFIG_KEYS if key in config}


def _merge_eval_config(
    existing: dict[str, Any] | None, incoming: dict[str, Any]
) -> dict[str, Any]:
    """Replace the stored ``config`` with an edited one, keeping what no edit resets.

    The requirement (``required``), the pass threshold and the version pin live in
    ``config`` or ``config["run_config"]`` and stay when the edit leaves them out.
    Any other setting the edit leaves out is removed: the editors leave out what a
    person cleared or what the new judge model does not take. An edit without
    ``run_config`` keeps the stored one.
    """
    if not isinstance(existing, dict) or not existing:
        return incoming

    merged = {**_kept_settings(existing), **incoming}
    for protected_key in ("required", "pass_threshold"):
        if (
            protected_key in existing
            and protected_key in incoming
            and incoming[protected_key] is None
        ):
            merged[protected_key] = existing[protected_key]

    existing_run_config = existing.get("run_config")
    incoming_run_config = incoming.get("run_config")
    if isinstance(existing_run_config, dict) and "run_config" not in incoming:
        merged["run_config"] = existing_run_config
    elif isinstance(existing_run_config, dict) and isinstance(
        incoming_run_config, dict
    ):
        merged_run_config = {
            **_kept_settings(existing_run_config),
            **incoming_run_config,
        }
        if (
            "pass_threshold" in existing_run_config
            and "pass_threshold" in incoming_run_config
            and incoming_run_config["pass_threshold"] is None
        ):
            merged_run_config["pass_threshold"] = existing_run_config["pass_threshold"]
        merged["run_config"] = merged_run_config

    incoming_rc_threshold = (
        incoming_run_config.get("pass_threshold")
        if isinstance(incoming_run_config, dict)
        else None
    )
    incoming_top_threshold = incoming.get("pass_threshold")
    if incoming_rc_threshold is not None and "pass_threshold" in merged:
        merged["pass_threshold"] = incoming_rc_threshold
    elif (
        incoming_top_threshold is not None
        and incoming_rc_threshold is None
        and isinstance(merged.get("run_config"), dict)
        and "pass_threshold" in merged["run_config"]
    ):
        merged["run_config"] = {
            **merged["run_config"],
            "pass_threshold": incoming_top_threshold,
        }

    return merged


def update_eval_config(
    eval_config, validated, *, organization, workspace, before_save=None
):
    """Apply the keys present in ``validated`` to ``eval_config`` and save it.

    Only the keys present are applied, so a missing key leaves its field as
    it is. ``before_save``, when given, is called with the changed but unsaved
    config and may raise ``EvalConfigEditRefused`` to keep it unsaved.
    """
    # Resolve new template if provided so config normalization uses the
    # right template schema.
    new_template = None
    if "template_id" in validated:
        template_id = validated.get("template_id")
        try:
            new_template = EvalTemplate.no_workspace_objects.get(
                visible_eval_template_query(organization, workspace),
                id=template_id,
                deleted=False,
            )
        except EvalTemplate.DoesNotExist as missing:
            raise EvalConfigEditRefused("Evaluation template not found") from missing

    # Update config if provided (similar to EditAndRunUserEvalView)
    new_config = validated.get("config")
    if new_config:
        existing_config = (
            eval_config.config if isinstance(eval_config.config, dict) else {}
        )
        template_config = (
            new_template.config if new_template else eval_config.eval_template.config
        )
        try:
            normalized_config = normalize_eval_runtime_config(
                template_config, new_config
            )
        except ValueError as e:
            raise EvalConfigEditRefused(str(e)) from e
        try:
            validate_eval_config_knowledge_bases(
                new_config, organization=organization, workspace=workspace
            )
            validate_eval_config_knowledge_bases(
                normalized_config, organization=organization, workspace=workspace
            )
        except KnowledgeBaseUnavailable as missing:
            raise EvalConfigEditRefused("Knowledge base not found") from missing
        if new_template and new_template.id != eval_config.eval_template_id:
            eval_config.config = normalized_config
        else:
            eval_config.config = _merge_eval_config(existing_config, normalized_config)
    elif new_template:
        # Template changed without new config: re-normalize existing config
        # against the new template's schema so it stays valid after the switch.
        try:
            eval_config.config = normalize_eval_runtime_config(
                new_template.config, eval_config.config
            )
        except ValueError as e:
            raise EvalConfigEditRefused(
                f"Cannot switch template: existing config is incompatible with new template. {str(e)}"
            ) from e

    # Update mapping if provided at top level
    if "mapping" in validated:
        eval_config.mapping = validated.get("mapping")

    # Update filters if provided
    if "filters" in validated:
        eval_config.filters = validated.get("filters") or []

    # Update other fields if provided
    if "name" in validated:
        new_name = validated.get("name")
        if (
            SimulateEvalConfig.objects.filter(
                run_test_id=eval_config.run_test_id,
                name=new_name,
                deleted=False,
            )
            .exclude(id=eval_config.id)
            .exists()
        ):
            raise EvalConfigEditRefused(
                f"An evaluation config with the name '{new_name}' already exists in this run test. Please use a different name."
            )
        eval_config.name = new_name
    if "model" in validated:
        eval_config.model = validated.get("model")
    if "error_localizer" in validated:
        eval_config.error_localizer = validated.get("error_localizer")
    if "kb_id" in validated:
        kb_id = validated.get("kb_id")
        if kb_id:
            try:
                eval_config.kb_id = resolve_eval_knowledge_base(
                    kb_id, organization=organization, workspace=workspace
                )
            except KnowledgeBaseUnavailable as missing:
                raise EvalConfigEditRefused("Knowledge base not found") from missing
        else:
            eval_config.kb_id = None

    # Re-validate mapping against the new template's input variables.
    # When template switches without an explicit mapping, the old
    # mapping keys can diverge from what the new template expects.
    if new_template and "mapping" not in validated and eval_config.mapping:
        template_config = new_template.config or {}
        required_keys = template_config.get("required_keys", []) or []
        optional_keys = template_config.get("optional_keys", []) or []
        valid_keys = set(required_keys) | set(optional_keys)
        invalid_keys = set(eval_config.mapping.keys()) - valid_keys
        if invalid_keys:
            raise EvalConfigEditRefused(
                f"Keys {sorted(invalid_keys)} are not valid input variables for the selected template. Valid keys: {sorted(valid_keys)}"
            )

    # Re-validate kb_id: clear it on template switch when not
    # explicitly provided, since the new template may not be
    # compatible with the old knowledge base.
    if new_template and "kb_id" not in validated:
        eval_config.kb_id = None

    # Switch template after config normalization so the existing config
    # is validated against the new template's schema.
    if new_template:
        eval_config.eval_template = new_template

    if before_save is not None:
        before_save(eval_config)

    # Save the eval config
    eval_config.save()
    return eval_config
