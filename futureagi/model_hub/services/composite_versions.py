"""Composite evaluator version snapshots and restore operations."""

import copy
import math
import uuid

from django.db import transaction
from django.db.models import Q

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.types import AGGREGATION_FUNCTIONS
from model_hub.utils.eval_list import derive_eval_type, infer_composite_eval_type

_MAX_REFUSAL_UTF16_UNITS = 240
_MAX_EVAL_NAME_UTF16_UNITS = 80
_ELLIPSIS = "\u2026"
_MIN_INT4 = -(2**31)
_MAX_INT4 = 2**31 - 1
_AXIS_MISMATCH_REASONS: dict[str, str] = {
    "code": "is not a code eval. This composite only accepts Code evals.",
    "choices": (
        "does not have labelled choice scores. "
        "This composite only accepts Choices evals."
    ),
    "pass_fail": (
        "is not a Pass/Fail eval. This composite only accepts Pass/Fail evals."
    ),
    "percentage": "is not a Score eval. This composite only accepts Score evals.",
}


class _InvalidChildPinError(ValueError):
    def __init__(self, message: str, *, child_id: str) -> None:
        super().__init__(message)
        self.child_id = child_id


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _truncate_utf16(text: str, max_units: int) -> str:
    if _utf16_len(text) <= max_units:
        return text
    limit = max_units - 1
    units = 0
    kept: list[str] = []
    for ch in text:
        ch_units = 2 if ord(ch) > 0xFFFF else 1
        if units + ch_units > limit:
            break
        kept.append(ch)
        units += ch_units
    return "".join(kept) + _ELLIPSIS


def _format_eval_name(name: object) -> str:
    normalized = " ".join(str(name or "").split())
    return _truncate_utf16(normalized, _MAX_EVAL_NAME_UTF16_UNITS)


class CompositeVersionNotRestorable(ValueError):
    """str(exc) is the message shown to the user."""

    def __init__(self, message: object) -> None:
        normalized = " ".join(str(message).split())
        super().__init__(_truncate_utf16(normalized, _MAX_REFUSAL_UTF16_UNITS))


def _validate_child_matches_axis(child_template, axis: str) -> None:
    """
    Raise ValueError if the child eval does not fit the composite's axis.

    Axis semantics:
      - pass_fail: child normalizes to a pass/fail boolean
      - percentage: child normalizes to a 0-1 float
      - choices: child has labelled choice scores
      - code: child is a code eval (eval_type == "code")

    A composite locks all children to one axis so aggregation numbers are
    interpretable (min as safety gate, pass_rate, weighted_avg etc.).
    """
    if not axis:
        return  # axis not set → legacy composite, skip enforcement

    cname = getattr(child_template, "name", "?")
    eval_type = getattr(child_template, "eval_type", "llm")
    output_norm = getattr(child_template, "output_type_normalized", None)
    choice_scores = getattr(child_template, "choice_scores", None)

    # Older / code-created templates may not have output_type_normalized set.
    # Derive it from config["output"] as a fallback so the axis check doesn't
    # incorrectly reject a Pass/Fail code eval.
    if not output_norm:
        _config_output = (getattr(child_template, "config", None) or {}).get(
            "output", ""
        )
        _output_map = {
            "Pass/Fail": "pass_fail",
            "score": "percentage",
            "choices": "choices",
        }
        output_norm = _output_map.get(_config_output)

    if axis == "code":
        if eval_type != "code":
            raise ValueError(
                f"Child '{cname}' is not a code eval. "
                f"This composite only accepts Code evals."
            )
        return

    if axis == "choices":
        if not choice_scores or not isinstance(choice_scores, dict):
            raise ValueError(
                f"Child '{cname}' does not have labelled choice scores. "
                f"This composite only accepts Choices evals."
            )
        return

    if axis == "pass_fail":
        if output_norm != "pass_fail":
            raise ValueError(
                f"Child '{cname}' is not a Pass/Fail eval. "
                f"This composite only accepts Pass/Fail evals."
            )
        return

    if axis == "percentage":
        if output_norm != "percentage":
            raise ValueError(
                f"Child '{cname}' is not a Score eval. "
                f"This composite only accepts Score evals."
            )
        return

    raise ValueError(f"Unknown composite child axis: {axis}")


def _resolve_child_pinned_versions(child_ids, child_pinned_versions):
    """Resolve child_id -> EvalTemplateVersion for composite child pins."""
    if child_pinned_versions is None:
        return None
    if not isinstance(child_pinned_versions, dict):
        raise ValueError(
            "child_pinned_versions must be an object mapping child_template_id "
            "to version_id."
        )

    allowed_child_ids = {str(child_id) for child_id in child_ids}
    normalized = {
        str(child_id): (str(version_id) if version_id else None)
        for child_id, version_id in child_pinned_versions.items()
    }
    unknown_child_ids = sorted(set(normalized) - allowed_child_ids)
    if unknown_child_ids:
        raise ValueError(
            "child_pinned_versions contains child ids that are not in "
            f"child_template_ids: {', '.join(unknown_child_ids)}"
        )

    parsed_uuids: dict[str, tuple[uuid.UUID, uuid.UUID]] = {}
    for child_id, version_id in normalized.items():
        if not version_id:
            continue
        try:
            child_uuid = uuid.UUID(child_id)
            version_uuid = uuid.UUID(version_id)
        except ValueError as exc:
            raise _InvalidChildPinError(
                f"Pinned version {version_id} is invalid for child template {child_id}.",
                child_id=child_id,
            ) from exc
        parsed_uuids[child_id] = (child_uuid, version_uuid)

    versions_by_key: dict[tuple[uuid.UUID, uuid.UUID], EvalTemplateVersion] = {}
    if parsed_uuids:
        versions = EvalTemplateVersion.objects.filter(
            id__in=[v_uuid for _, v_uuid in parsed_uuids.values()],
            eval_template_id__in=[c_uuid for c_uuid, _ in parsed_uuids.values()],
            deleted=False,
        )
        for version in versions:
            versions_by_key[(version.eval_template_id, version.id)] = version

    resolved: dict[str, EvalTemplateVersion | None] = {}
    for child_id, version_id in normalized.items():
        if not version_id:
            resolved[child_id] = None
            continue
        matched_version = versions_by_key.get(parsed_uuids[child_id])
        if matched_version is None:
            raise _InvalidChildPinError(
                f"Pinned version {version_id} is invalid for child template {child_id}.",
                child_id=child_id,
            )
        resolved[child_id] = matched_version
    return resolved


def composite_version_snapshot(parent, links) -> dict:
    return {
        # The composite's jury, or None for an ordinary composite, so a version
        # saved without one never runs a jury saved later.
        "jury": copy.deepcopy((parent.config or {}).get("jury")),
        "aggregation_enabled": parent.aggregation_enabled,
        "aggregation_function": parent.aggregation_function,
        "composite_child_axis": parent.composite_child_axis or "",
        "children": [
            {
                "child_id": str(link.child_id),
                "child_name": link.child.name,
                "order": link.order,
                "weight": link.weight,
                "config": link.config or {},
                "pinned_version_id": (
                    str(link.pinned_version_id) if link.pinned_version_id else None
                ),
            }
            for link in links
        ],
    }


def find_composite_children(
    child_ids, *, organization, user_child_scope
) -> dict[str, EvalTemplate]:
    valid_ids: list[uuid.UUID] = []
    for raw_id in child_ids:
        try:
            valid_ids.append(uuid.UUID(str(raw_id)))
        except ValueError:
            continue
    if not valid_ids:
        return {}
    owner_q = Q(owner=OwnerChoices.SYSTEM.value)
    if organization is not None:
        owner_q |= (
            Q(owner=OwnerChoices.USER.value, organization=organization)
            & user_child_scope
        )
    children = EvalTemplate.no_workspace_objects.filter(
        id__in=valid_ids, deleted=False
    ).filter(owner_q)
    return {str(child.id): child for child in children}


def _validate_and_apply_restore(
    locked_parent: EvalTemplate,
    version: EvalTemplateVersion,
    *,
    organization,
    user_child_scope,
    missing_child_remedy: str = "",
) -> None:
    snapshot = version.config_snapshot
    if not isinstance(snapshot, dict):
        raise CompositeVersionNotRestorable(
            "This version does not record its evaluators."
        )

    children_spec = snapshot.get("children")
    if not isinstance(children_spec, list) or not children_spec:
        raise CompositeVersionNotRestorable(
            "This version does not record its evaluators."
        )

    child_ids: list[str] = []
    seen_child_ids: set[str] = set()
    recorded_names: dict[str, str] = {}
    parsed_children: list[tuple[str, int, float, dict, str | None]] = []
    for entry in children_spec:
        if not isinstance(entry, dict):
            raise CompositeVersionNotRestorable(
                "This version does not record its evaluators."
            )
        raw_child_id = entry.get("child_id")
        order = entry.get("order")
        if (
            raw_child_id is None
            or not str(raw_child_id).strip()
            or not isinstance(order, int)
            or isinstance(order, bool)
            or not (_MIN_INT4 <= order <= _MAX_INT4)
        ):
            raise CompositeVersionNotRestorable(
                "This version does not record its evaluators."
            )
        raw_id_str = str(raw_child_id).strip()
        try:
            cid = str(uuid.UUID(raw_id_str))
        except ValueError:
            cid = raw_id_str
        if cid in seen_child_ids:
            raise CompositeVersionNotRestorable(
                "This version does not record its evaluators."
            )
        seen_child_ids.add(cid)
        child_ids.append(cid)
        normalized_name = " ".join(str(entry.get("child_name") or "").split())
        recorded_names[cid] = normalized_name or cid

        raw_config = entry.get("config")
        if raw_config is not None and not isinstance(raw_config, dict):
            raise CompositeVersionNotRestorable(
                f"Evaluator '{_format_eval_name(recorded_names[cid])}' has an "
                "invalid configuration."
            )
        raw_weight = entry.get("weight")
        if raw_weight is None:
            weight = 1.0
        else:
            if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)):
                raise CompositeVersionNotRestorable(
                    f"Evaluator '{_format_eval_name(recorded_names[cid])}' has an "
                    "invalid weight."
                )
            try:
                weight = float(raw_weight)
            except OverflowError:
                raise CompositeVersionNotRestorable(
                    f"Evaluator '{_format_eval_name(recorded_names[cid])}' has an "
                    "invalid weight."
                ) from None
            if not math.isfinite(weight):
                raise CompositeVersionNotRestorable(
                    f"Evaluator '{_format_eval_name(recorded_names[cid])}' has an "
                    "invalid weight."
                )
        raw_pinned_version_id = entry.get("pinned_version_id")
        if raw_pinned_version_id is not None and not isinstance(
            raw_pinned_version_id, str
        ):
            raise CompositeVersionNotRestorable(
                f"Evaluator '{_format_eval_name(recorded_names[cid])}' has a pinned "
                "version that no longer exists."
            )
        parsed_children.append(
            (
                cid,
                order,
                weight,
                raw_config or {},
                raw_pinned_version_id,
            )
        )

    found_children = find_composite_children(
        child_ids,
        organization=organization,
        user_child_scope=user_child_scope,
    )
    for cid in child_ids:
        if cid not in found_children:
            raise CompositeVersionNotRestorable(
                f"Evaluator '{_format_eval_name(recorded_names[cid])}' "
                f"no longer exists or cannot be used.{missing_child_remedy}"
            )

    ordered_children = [found_children[cid] for cid in child_ids]
    for child in ordered_children:
        if child.template_type == "composite":
            raise CompositeVersionNotRestorable(
                f"Evaluator '{_format_eval_name(child.name)}' is a composite "
                "evaluator; composite evaluators cannot contain other composite "
                "evaluators."
            )

    if "composite_child_axis" in snapshot:
        raw_axis = snapshot["composite_child_axis"]
        if raw_axis is not None and not isinstance(raw_axis, str):
            raise CompositeVersionNotRestorable(
                "Composite child axis in this version is invalid."
            )
        axis = raw_axis or ""
    else:
        axis = locked_parent.composite_child_axis or ""
    if axis:
        for child in ordered_children:
            try:
                _validate_child_matches_axis(child, axis)
            except ValueError as exc:
                reason = _AXIS_MISMATCH_REASONS.get(axis)
                if reason is not None:
                    raise CompositeVersionNotRestorable(
                        f"Evaluator '{_format_eval_name(child.name)}' {reason}"
                    ) from exc
                raise CompositeVersionNotRestorable(
                    f"Composite child axis '{_format_eval_name(axis)}' is not "
                    "supported."
                ) from exc

    pin_map = {
        cid: pinned_version_id
        for cid, _order, _weight, _cfg, pinned_version_id in parsed_children
        if pinned_version_id
    }
    resolved_pins: dict[str, EvalTemplateVersion | None] = {}
    if pin_map:
        try:
            resolved_pins = _resolve_child_pinned_versions(child_ids, pin_map) or {}
        except _InvalidChildPinError as exc:
            failed_name = recorded_names.get(exc.child_id, exc.child_id)
            raise CompositeVersionNotRestorable(
                f"Evaluator '{_format_eval_name(failed_name)}' has a pinned "
                "version that no longer exists."
            ) from exc
        except ValueError as exc:
            raise CompositeVersionNotRestorable(str(exc)) from exc

    if "aggregation_enabled" in snapshot and not isinstance(
        snapshot["aggregation_enabled"], bool
    ):
        raise CompositeVersionNotRestorable(
            "Aggregation enabled setting in this version is invalid."
        )

    if "aggregation_function" in snapshot:
        agg_fn = snapshot["aggregation_function"]
        if agg_fn not in AGGREGATION_FUNCTIONS:
            raise CompositeVersionNotRestorable(
                f"Aggregation function '{_format_eval_name(agg_fn)}' is not a "
                "known function."
            )

    CompositeEvalChild.objects.filter(parent=locked_parent, deleted=False).update(
        deleted=True
    )
    CompositeEvalChild.objects.bulk_create(
        [
            CompositeEvalChild(
                parent=locked_parent,
                child=found_children[cid],
                order=order,
                weight=weight,
                config=copy.deepcopy(cfg),
                pinned_version=resolved_pins.get(cid),
            )
            for cid, order, weight, cfg, _pinned_version_id in parsed_children
        ]
    )

    update_fields: list[str] = ["updated_at"]
    if "aggregation_enabled" in snapshot:
        locked_parent.aggregation_enabled = snapshot["aggregation_enabled"]
        update_fields.append("aggregation_enabled")
    if "aggregation_function" in snapshot:
        locked_parent.aggregation_function = snapshot["aggregation_function"]
        update_fields.append("aggregation_function")
    if "composite_child_axis" in snapshot:
        locked_parent.composite_child_axis = axis
        update_fields.append("composite_child_axis")
    if version.pass_threshold is not None:
        locked_parent.pass_threshold = version.pass_threshold
        update_fields.append("pass_threshold")
    if version.criteria is not None:
        locked_parent.description = version.criteria
        update_fields.append("description")
    if version.eval_tags is not None:
        locked_parent.eval_tags = list(version.eval_tags)
        update_fields.append("eval_tags")
    # A version that records its jury (None for an ordinary composite) makes
    # that jury, or its absence, the live one. A version saved before juries
    # were versioned has no jury key and leaves the live jury as it is, the
    # same rule jury_definition applies when such a version runs.
    if "jury" in snapshot:
        live_config = dict(locked_parent.config or {})
        if snapshot["jury"]:
            live_config["jury"] = copy.deepcopy(snapshot["jury"])
        else:
            live_config.pop("jury", None)
        if live_config != (locked_parent.config or {}):
            locked_parent.config = live_config
            update_fields.append("config")
    locked_parent.eval_type = infer_composite_eval_type(
        derive_eval_type(child) for child in ordered_children
    )
    update_fields.append("eval_type")
    locked_parent.save(update_fields=update_fields)


def _lock_parent_and_version(
    parent, version, *, organization
) -> tuple[EvalTemplate, EvalTemplateVersion]:
    if organization is None:
        raise CompositeVersionNotRestorable(
            "Organization is required to restore a composite version."
        )

    locked_parent = (
        EvalTemplate.no_workspace_objects.select_for_update(of=("self",))
        .select_related("organization", "workspace")
        .filter(
            pk=parent.pk,
            deleted=False,
            organization=organization,
            owner=OwnerChoices.USER.value,
            template_type="composite",
        )
        .first()
    )
    if locked_parent is None:
        raise CompositeVersionNotRestorable("Composite evaluator no longer exists.")

    locked_version = (
        EvalTemplateVersion.objects.filter(
            pk=version.pk,
            eval_template=locked_parent,
            deleted=False,
        )
        .select_related("organization", "workspace")
        .first()
    )
    if locked_version is None:
        raise CompositeVersionNotRestorable("This version no longer exists.")

    return locked_parent, locked_version


def set_composite_default(parent, version, *, organization, user_child_scope) -> None:
    with transaction.atomic():
        locked_parent, locked_version = _lock_parent_and_version(
            parent, version, organization=organization
        )
        _validate_and_apply_restore(
            locked_parent,
            locked_version,
            organization=organization,
            user_child_scope=user_child_scope,
        )
        EvalTemplateVersion.objects.filter(
            eval_template=locked_parent, is_default=True
        ).exclude(pk=locked_version.pk).update(is_default=False)
        locked_version.is_default = True
        locked_version.save(update_fields=["is_default"])


def restore_composite_as_new_version(
    parent, source_version, *, organization, user_child_scope, user
) -> EvalTemplateVersion:
    with transaction.atomic():
        locked_parent, locked_version = _lock_parent_and_version(
            parent, source_version, organization=organization
        )
        _validate_and_apply_restore(
            locked_parent,
            locked_version,
            organization=organization,
            user_child_scope=user_child_scope,
        )
        new_version: EvalTemplateVersion = EvalTemplateVersion.objects.create_version(
            eval_template=locked_parent,
            prompt_messages=copy.deepcopy(locked_version.prompt_messages or []),
            config_snapshot=copy.deepcopy(locked_version.config_snapshot or {}),
            criteria=locked_version.criteria or "",
            model=locked_version.model or "",
            user=user,
            organization=organization,
            workspace=getattr(locked_parent, "workspace", None),
            output_type_normalized=locked_version.output_type_normalized,
            pass_threshold=locked_version.pass_threshold,
            choice_scores=copy.deepcopy(locked_version.choice_scores),
            error_localizer_enabled=locked_version.error_localizer_enabled,
            eval_tags=(
                list(locked_version.eval_tags)
                if locked_version.eval_tags is not None
                else None
            ),
            choices=copy.deepcopy(locked_version.choices),
            multi_choice=locked_version.multi_choice,
            make_default=True,
        )
        return new_version


def duplicate_composite(
    source: EvalTemplate,
    *,
    name: str,
    organization,
    workspace,
    user_child_scope,
    user,
) -> EvalTemplate:
    """Atomically clone a composite evaluator, its live child links, and v1."""
    with transaction.atomic():
        locked_source = (
            EvalTemplate.no_workspace_objects.select_for_update(of=("self",))
            .filter(
                pk=source.pk,
                organization=organization,
                owner=OwnerChoices.USER.value,
                deleted=False,
                template_type="composite",
            )
            .first()
        )
        if locked_source is None:
            raise EvalTemplate.DoesNotExist

        source_links = list(
            CompositeEvalChild.objects.filter(parent=locked_source, deleted=False)
            .select_related("child")
            .order_by("order", "id")
        )
        if not source_links:
            raise CompositeVersionNotRestorable(
                "Composite evaluator has no evaluators to duplicate."
            )

        config_snapshot = composite_version_snapshot(locked_source, source_links)
        target_workspace = workspace or locked_source.workspace
        new_parent = EvalTemplate.objects.create(
            name=name,
            description=locked_source.description or "",
            organization=organization,
            workspace=target_workspace,
            owner=OwnerChoices.USER.value,
            eval_tags=list(locked_source.eval_tags or []),
            visible_ui=locked_source.visible_ui,
            proxy_agi=locked_source.proxy_agi,
            template_type="composite",
            pass_threshold=locked_source.pass_threshold,
        )
        # Validate snapshot and materialize child links before persisting v1 so
        # non-finite float weights raise CompositeVersionNotRestorable instead of
        # a Postgres jsonb DataError.
        draft_v1 = EvalTemplateVersion(
            config_snapshot=config_snapshot,
            criteria=new_parent.description or "",
            pass_threshold=new_parent.pass_threshold,
            eval_tags=list(new_parent.eval_tags or []),
        )
        _validate_and_apply_restore(
            new_parent,
            draft_v1,
            organization=organization,
            user_child_scope=user_child_scope,
            missing_child_remedy=(
                " Edit and save this composite to remove it, then duplicate again."
            ),
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=new_parent,
            prompt_messages=[],
            config_snapshot=config_snapshot,
            criteria=draft_v1.criteria,
            model="",
            user=user,
            organization=organization,
            workspace=new_parent.workspace,
            pass_threshold=draft_v1.pass_threshold,
            eval_tags=list(draft_v1.eval_tags or []),
            make_default=True,
        )
        return new_parent
