import copy
import uuid
from collections import Counter
from typing import Any

import structlog
from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    SAVE_ADDED_MODEL_KEY,
    VERSION_SNAPSHOT_FIELDS,
    counts_as_differing,
    differing_graded_fields,
)
from model_hub.services.eval_version_drift_report import (
    count_kept_from_row_holes,
    format_kept_from_row_holes,
)

logger = structlog.get_logger(__name__)

_CHUNK_SIZE = 500


def _iter_chunks(qs, *, pk_field: str = "id", chunk_size: int = _CHUNK_SIZE):
    ordered = qs.order_by(pk_field)
    last_pk = None
    while True:
        page_qs = (
            ordered.filter(**{f"{pk_field}__gt": last_pk})
            if last_pk is not None
            else ordered
        )
        batch = list(page_qs[:chunk_size])
        if not batch:
            return
        yield from batch
        if len(batch) < chunk_size:
            return
        last = batch[-1]
        last_pk = last[pk_field] if isinstance(last, dict) else getattr(last, pk_field)


def _select_default(live_versions: list[EvalTemplateVersion]) -> EvalTemplateVersion:
    for version in reversed(live_versions):
        if version.is_default:
            return version
    return live_versions[-1]


def _prospective_snapshot(template: EvalTemplate) -> EvalTemplateVersion:
    """Build an unsaved version matching what ``create_version`` stores from ``template``."""
    cfg = copy.deepcopy(template.config) if isinstance(template.config, dict) else {}
    return EvalTemplateVersion(
        eval_template=template,
        version_number=0,
        prompt_messages=cfg.get("messages") or [],
        config_snapshot=cfg,
        criteria=template.criteria or "",
        model=template.model or "",
        output_type_normalized=template.output_type_normalized,
        pass_threshold=template.pass_threshold,
        choice_scores=copy.deepcopy(template.choice_scores),
        error_localizer_enabled=template.error_localizer_enabled,
        eval_tags=list(template.eval_tags or []),
        choices=copy.deepcopy(template.choices),
        multi_choice=template.multi_choice,
    )


def _remaining_diff_after_snapshot(template: EvalTemplate) -> list[str]:
    return differing_graded_fields(template, _prospective_snapshot(template))


def _plan_version_fills(
    template: EvalTemplate,
    version: EvalTemplateVersion,
) -> dict[str, Any]:
    """Compute in-place hole fills for one live version without overwriting values.

    Fills empty ``config_snapshot``, empty ``criteria``, empty ``model``, and
    any NULL ``VERSION_SNAPSHOT_FIELDS`` column from the template's current row
    when the row holds a value. Fields empty on both row and version stay empty.
    """
    updates: dict[str, Any] = {}

    if (
        not version.config_snapshot
        and isinstance(template.config, dict)
        and template.config
    ):
        updates["config_snapshot"] = copy.deepcopy(template.config)

    if not version.criteria and template.criteria:
        updates["criteria"] = template.criteria

    if not version.model and template.model:
        updates["model"] = template.model

    for snap in VERSION_SNAPSHOT_FIELDS:
        if getattr(version, snap.name) is not None:
            continue
        row_val = getattr(template, snap.name)
        if row_val is None:
            continue
        if snap.transform is not None:
            updates[snap.name] = snap.transform(row_val)
        else:
            updates[snap.name] = copy.deepcopy(row_val)

    return updates


def _create_aligned_version(template: EvalTemplate) -> EvalTemplateVersion:
    """Save ``template``'s current working copy as its newest default version."""
    cfg = copy.deepcopy(template.config) if isinstance(template.config, dict) else {}
    # create_version snapshots the seven nullable columns from eval_template
    # automatically, but does not read model from eval_template; pass it here
    # so the new version never introduces a fillable model hole.
    version: EvalTemplateVersion = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=cfg.get("messages") or [],
        config_snapshot=cfg,
        criteria=template.criteria or "",
        model=template.model or "",
        user=None,
        organization=template.organization,
        workspace=getattr(template, "workspace", None),
    )
    return version


def _count_skipped(target_uuid: uuid.UUID | None) -> dict[str, int]:
    live_templates = EvalTemplate.no_workspace_objects.filter(deleted=False)
    if target_uuid is not None:
        live_templates = live_templates.filter(pk=target_uuid)

    has_live_version = EvalTemplateVersion.objects.filter(
        eval_template_id=OuterRef("pk"),
        deleted=False,
    )
    composites = live_templates.filter(template_type=COMPOSITE).count()
    system_templates = (
        live_templates.filter(owner=OwnerChoices.SYSTEM.value)
        .exclude(template_type=COMPOSITE)
        .count()
    )
    versionless_templates = (
        live_templates.filter(owner=OwnerChoices.USER.value)
        .exclude(template_type=COMPOSITE)
        .filter(~Exists(has_live_version))
        .count()
    )
    return {
        "composites": composites,
        "system_templates": system_templates,
        "versionless_templates": versionless_templates,
    }


def _evaluate_template_readonly(
    template: EvalTemplate,
    *,
    aligned_items: list[dict[str, Any]],
    aligned_count_per_field: Counter[str],
    filled_count_per_field: Counter[str],
    save_only_ids: list[str],
    unalignable_items: list[dict[str, Any]],
) -> int:
    live_versions: list[EvalTemplateVersion] | None = getattr(
        template, "_live_versions", None
    )
    if live_versions is None:
        live_versions = list(
            EvalTemplateVersion.objects.filter(
                eval_template=template, deleted=False
            ).order_by("version_number")
        )
    if not live_versions:
        return 0

    default_version = _select_default(live_versions)
    diffs = differing_graded_fields(template, default_version)
    if counts_as_differing(diffs):
        remaining = _remaining_diff_after_snapshot(template)
        if counts_as_differing(remaining) and remaining == diffs:
            unalignable_items.append(
                {
                    "template_id": str(template.id),
                    "fields": diffs,
                    "reason": "saving row as a new version does not resolve diff",
                }
            )
        else:
            aligned_items.append(
                {
                    "template_id": str(template.id),
                    "fields": diffs,
                    "previous_default_version_number": default_version.version_number,
                    "new_version_id": None,
                    "new_version_number": None,
                }
            )
            for field_name in diffs:
                aligned_count_per_field[field_name] += 1
            if counts_as_differing(remaining):
                unalignable_items.append(
                    {
                        "template_id": str(template.id),
                        "fields": remaining,
                        "reason": "residual diff remains after saving row as a new version",
                    }
                )
    elif diffs == [SAVE_ADDED_MODEL_KEY]:
        save_only_ids.append(str(template.id))

    versions_filled = 0
    for version in live_versions:
        updates = _plan_version_fills(template, version)
        if not updates:
            continue
        versions_filled += 1
        for field_name in updates:
            filled_count_per_field[field_name] += 1
    return versions_filled


def _align_single_template_write(
    template_pk: uuid.UUID,
) -> dict[str, Any]:
    """Align one single user template and fill holes across its live versions atomically."""
    aligned_item: dict[str, Any] | None = None
    save_only_id: str | None = None
    unalignable_item: dict[str, Any] | None = None
    filled_count = 0
    filled_field_counts: Counter[str] = Counter()

    with transaction.atomic():
        locked_template = (
            EvalTemplate.no_workspace_objects.select_for_update()
            .filter(
                pk=template_pk,
                deleted=False,
                owner=OwnerChoices.USER.value,
            )
            .exclude(template_type=COMPOSITE)
            .first()
        )
        if locked_template is None:
            return {
                "aligned": None,
                "save_only_id": None,
                "unalignable": None,
                "filled_count": 0,
                "filled_field_counts": filled_field_counts,
            }

        live_versions = list(
            EvalTemplateVersion.objects.select_for_update()
            .filter(eval_template=locked_template, deleted=False)
            .order_by("version_number")
        )
        if not live_versions:
            return {
                "aligned": None,
                "save_only_id": None,
                "unalignable": None,
                "filled_count": 0,
                "filled_field_counts": filled_field_counts,
            }

        default_version = _select_default(live_versions)
        diffs = differing_graded_fields(locked_template, default_version)
        if counts_as_differing(diffs):
            remaining = _remaining_diff_after_snapshot(locked_template)
            if counts_as_differing(remaining) and remaining == diffs:
                unalignable_item = {
                    "template_id": str(locked_template.id),
                    "fields": diffs,
                    "reason": "saving row as a new version does not resolve diff",
                }
            else:
                new_version = _create_aligned_version(locked_template)
                aligned_item = {
                    "template_id": str(locked_template.id),
                    "fields": diffs,
                    "previous_default_version_number": default_version.version_number,
                    "new_version_id": str(new_version.id),
                    "new_version_number": new_version.version_number,
                }
                if counts_as_differing(remaining):
                    unalignable_item = {
                        "template_id": str(locked_template.id),
                        "fields": remaining,
                        "reason": "residual diff remains after saving row as a new version",
                    }
        elif diffs == [SAVE_ADDED_MODEL_KEY]:
            save_only_id = str(locked_template.id)

        for version in live_versions:
            updates = _plan_version_fills(locked_template, version)
            if not updates:
                continue
            for field_name, val in updates.items():
                setattr(version, field_name, val)
            version.save(update_fields=[*updates.keys(), "updated_at"])
            filled_count += 1
            for field_name in updates:
                filled_field_counts[field_name] += 1

    return {
        "aligned": aligned_item,
        "save_only_id": save_only_id,
        "unalignable": unalignable_item,
        "filled_count": filled_count,
        "filled_field_counts": filled_field_counts,
    }


def run_alignment_pass(
    *,
    write: bool = False,
    template_id: str | None = None,
) -> dict[str, Any]:
    """Align differing single user templates and fill holes on their live versions.

    Dry-run by default (``write=False`` executes SELECT queries only and writes
    nothing). With ``write=True``, processes each eligible template inside its
    own transaction locked with ``SELECT ... FOR UPDATE``.
    """
    target_uuid: uuid.UUID | None = None
    if template_id is not None:
        try:
            target_uuid = uuid.UUID(str(template_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"Invalid template_id UUID: {template_id!r}") from exc
        if not EvalTemplate.all_objects.filter(pk=target_uuid).exists():
            raise ValueError(f"EvalTemplate {target_uuid} not found")

    holes_before = count_kept_from_row_holes(template_id=target_uuid)
    skipped_counts = _count_skipped(target_uuid)

    has_live_version = EvalTemplateVersion.objects.filter(
        eval_template_id=OuterRef("pk"),
        deleted=False,
    )
    eligible_qs = EvalTemplate.no_workspace_objects.filter(
        Exists(has_live_version),
        deleted=False,
        owner=OwnerChoices.USER.value,
    ).exclude(template_type=COMPOSITE)
    if target_uuid is not None:
        eligible_qs = eligible_qs.filter(pk=target_uuid)

    templates_scanned = 0
    aligned_items: list[dict[str, Any]] = []
    aligned_count_per_field: Counter[str] = Counter()
    filled_count = 0
    filled_count_per_field: Counter[str] = Counter()
    save_only_ids: list[str] = []
    unalignable_items: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    if not write:
        dry_qs = eligible_qs.prefetch_related(
            Prefetch(
                "versions",
                queryset=EvalTemplateVersion.objects.filter(deleted=False).order_by(
                    "version_number"
                ),
                to_attr="_live_versions",
            )
        )
        for template in _iter_chunks(dry_qs):
            templates_scanned += 1
            filled_count += _evaluate_template_readonly(
                template,
                aligned_items=aligned_items,
                aligned_count_per_field=aligned_count_per_field,
                filled_count_per_field=filled_count_per_field,
                save_only_ids=save_only_ids,
                unalignable_items=unalignable_items,
            )
        holes_after = None
    else:
        for row in _iter_chunks(eligible_qs.values("id")):
            templates_scanned += 1
            template_pk = row["id"]
            try:
                outcome = _align_single_template_write(template_pk)
            except Exception as exc:
                logger.warning(
                    "eval_version_alignment_failed",
                    template_id=str(template_pk),
                    error_type=type(exc).__name__,
                    exc_info=True,
                )
                errors.append(
                    {
                        "template_id": str(template_pk),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue

            if outcome["aligned"] is not None:
                aligned_items.append(outcome["aligned"])
                for field_name in outcome["aligned"]["fields"]:
                    aligned_count_per_field[field_name] += 1
            if outcome["save_only_id"] is not None:
                save_only_ids.append(outcome["save_only_id"])
            if outcome["unalignable"] is not None:
                unalignable_items.append(outcome["unalignable"])
            filled_count += outcome["filled_count"]
            filled_count_per_field.update(outcome["filled_field_counts"])

        holes_after = count_kept_from_row_holes(template_id=target_uuid)

    return {
        "mode": "write" if write else "dry_run",
        "templates_scanned": templates_scanned,
        "templates_aligned": {
            "count": len(aligned_items),
            "count_per_field": dict(sorted(aligned_count_per_field.items())),
            "items": aligned_items,
        },
        "versions_filled": {
            "count": filled_count,
            "count_per_field": dict(sorted(filled_count_per_field.items())),
        },
        "holes_before": holes_before,
        "holes_after": holes_after,
        "skipped_save_model_key_only": {
            "count": len(save_only_ids),
            "template_ids": save_only_ids,
        },
        "skipped_counts": skipped_counts,
        "unalignable_templates": {
            "count": len(unalignable_items),
            "items": unalignable_items,
        },
        "errors": errors,
    }


def format_alignment_report(result: dict[str, Any]) -> str:
    """Format the alignment pass summary into plain text (no per-template lines)."""
    mode_label = "WRITE" if result["mode"] == "write" else "DRY RUN (no writes)"
    lines: list[str] = [
        f"Eval version alignment pass — mode={mode_label}",
        f"templates_scanned={result['templates_scanned']}",
    ]

    aligned = result["templates_aligned"]
    lines.append(f"templates_aligned: count={aligned['count']}")
    if aligned["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in aligned["count_per_field"].items())
        lines.append(f"   count_per_field: {per_field}")

    filled = result["versions_filled"]
    lines.append(f"versions_filled: count={filled['count']}")
    if filled["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in filled["count_per_field"].items())
        lines.append(f"   count_per_field: {per_field}")

    skipped = result["skipped_counts"]
    save_only_count = result["skipped_save_model_key_only"]["count"]
    lines.append(
        f"skipped: save_model_key_only={save_only_count}, "
        f"composites={skipped['composites']}, "
        f"system_templates={skipped['system_templates']}, "
        f"versionless_templates={skipped['versionless_templates']}"
    )

    hb = result["holes_before"]
    lines.append(
        f"holes_before (total={hb['total']}, "
        f"default={hb['default']}, pinned={hb['pinned']}, other={hb['other']})"
    )
    lines.extend(format_kept_from_row_holes(hb, indent="   "))

    ha = result["holes_after"]
    if ha is not None:
        lines.append(
            f"holes_after (total={ha['total']}, "
            f"default={ha['default']}, pinned={ha['pinned']}, other={ha['other']})"
        )
        lines.extend(format_kept_from_row_holes(ha, indent="   "))

    unalignable = result["unalignable_templates"]
    if unalignable["count"]:
        lines.append(f"unalignable_templates: count={unalignable['count']}")
        for item in unalignable["items"]:
            lines.append(
                f"   template_id={item['template_id']} "
                f"fields={','.join(item['fields'])} reason={item['reason']}"
            )

    if result["errors"]:
        lines.append(f"errors: count={len(result['errors'])}")
        for err in result["errors"]:
            lines.append(f"   template_id={err['template_id']} error={err['error']}")

    return "\n".join(lines)
