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
    SNAPSHOT_FIELD_BY_NAME,
    counts_as_differing,
    differing_graded_fields,
    recover_version_field_from_config,
    resolve_version_model,
    resolved_snapshot_values,
)
from model_hub.services.eval_version_drift_report import (
    classify_blank_fields,
    classify_kept_from_row_holes,
    count_kept_from_row_holes,
    count_pinned_blanks,
    format_kept_from_row_holes,
    format_pinned_blanks,
    get_pinned_version_ids,
)

logger = structlog.get_logger(__name__)

ALIGNMENT_PASS_SOURCE = "alignment_pass"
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
    """Build an unsaved version matching what ``_create_aligned_version`` stores."""
    cfg = copy.deepcopy(template.config) if isinstance(template.config, dict) else {}
    draft = EvalTemplateVersion(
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
    draft.model = resolve_version_model(draft)
    for field_name, val in resolved_snapshot_values(draft).items():
        if getattr(draft, field_name) is None and val is not None:
            setattr(draft, field_name, val)
    return draft


def _real_diffs(diffs: list[str]) -> list[str]:
    return [field for field in diffs if field != SAVE_ADDED_MODEL_KEY]


def _remaining_real_diffs_after_snapshot(template: EvalTemplate) -> list[str]:
    return _real_diffs(
        differing_graded_fields(template, _prospective_snapshot(template))
    )


def _plan_version_fills(
    template: EvalTemplate,
    version: EvalTemplateVersion,
    *,
    is_pinned: bool,
) -> dict[str, Any]:
    """Compute in-place hole fills for one live version without overwriting values.

    Empty ``config_snapshot`` and empty ``criteria`` are filled only on pinned
    versions so unpinned historical versions keep their stored text intact.
    Kept-from-row holes (empty ``model`` and NULL ``VERSION_SNAPSHOT_FIELDS``)
    are delegated to ``classify_kept_from_row_holes`` so fill logic and the
    report's ``row_has_value`` count share one classifier.
    """
    updates: dict[str, Any] = {}

    if is_pinned:
        fillable_blanks, _empty_blanks = classify_blank_fields(template, version)
        for field_name in fillable_blanks:
            if field_name == "config_snapshot":
                updates["config_snapshot"] = copy.deepcopy(template.config)
            elif field_name == "criteria":
                updates["criteria"] = template.criteria

    fillable_kept_from_row, _empty_too = classify_kept_from_row_holes(template, version)
    for field_name in fillable_kept_from_row:
        if field_name == "model":
            updates["model"] = resolve_version_model(version) or template.model
            continue
        snap = SNAPSHOT_FIELD_BY_NAME[field_name]
        found, recovered = recover_version_field_from_config(version, snap.name)
        if found and recovered is not None:
            updates[snap.name] = recovered
            continue
        row_val = getattr(template, snap.name)
        if snap.transform is not None:
            updates[snap.name] = snap.transform(row_val)
        else:
            updates[snap.name] = copy.deepcopy(row_val)

    return updates


def _create_aligned_version(
    template: EvalTemplate,
    *,
    previous_default_version_id: uuid.UUID | None = None,
) -> EvalTemplateVersion:
    """Save ``template``'s current working copy as its newest default version."""
    snapshot = _prospective_snapshot(template)
    version: EvalTemplateVersion = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=snapshot.prompt_messages,
        config_snapshot=snapshot.config_snapshot,
        criteria=snapshot.criteria,
        model=snapshot.model,
        user=None,
        organization=template.organization,
        workspace=getattr(template, "workspace", None),
        output_type_normalized=snapshot.output_type_normalized,
        pass_threshold=snapshot.pass_threshold,
        choice_scores=snapshot.choice_scores,
        error_localizer_enabled=snapshot.error_localizer_enabled,
        eval_tags=snapshot.eval_tags,
        choices=snapshot.choices,
        multi_choice=snapshot.multi_choice,
        created_source=ALIGNMENT_PASS_SOURCE,
        previous_default_version_id=previous_default_version_id,
        make_default=True,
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
    pinned_version_ids: set[uuid.UUID],
    aligned_count_per_field: Counter[str],
    filled_count_per_field: Counter[str],
    unalignable_count_per_field: Counter[str],
) -> tuple[int, int, int, int]:
    """Return ``(aligned, filled_versions, save_only, unalignable)`` counts."""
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
        return (0, 0, 0, 0)

    aligned = 0
    save_only = 0
    unalignable = 0

    default_version = _select_default(live_versions)
    diffs = differing_graded_fields(template, default_version)
    if counts_as_differing(diffs):
        real_before = _real_diffs(diffs)
        real_after = _remaining_real_diffs_after_snapshot(template)
        if not (set(real_before) - set(real_after)):
            unalignable = 1
            for field_name in real_before:
                unalignable_count_per_field[field_name] += 1
        else:
            aligned = 1
            for field_name in real_before:
                aligned_count_per_field[field_name] += 1
            if real_after:
                unalignable = 1
                for field_name in real_after:
                    unalignable_count_per_field[field_name] += 1
    elif diffs == [SAVE_ADDED_MODEL_KEY]:
        save_only = 1

    versions_filled = 0
    for version in live_versions:
        updates = _plan_version_fills(
            template, version, is_pinned=(version.id in pinned_version_ids)
        )
        if not updates:
            continue
        versions_filled += 1
        for field_name in updates:
            filled_count_per_field[field_name] += 1

    return (aligned, versions_filled, save_only, unalignable)


def _align_single_template_write(
    template_pk: uuid.UUID,
) -> dict[str, Any]:
    """Align one single user template and fill holes across its live versions atomically."""
    aligned = False
    aligned_fields: list[str] = []
    save_only = False
    unalignable = False
    unalignable_fields: list[str] = []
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
                "aligned": False,
                "aligned_fields": aligned_fields,
                "save_only": False,
                "unalignable": False,
                "unalignable_fields": unalignable_fields,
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
                "aligned": False,
                "aligned_fields": aligned_fields,
                "save_only": False,
                "unalignable": False,
                "unalignable_fields": unalignable_fields,
                "filled_count": 0,
                "filled_field_counts": filled_field_counts,
            }

        pinned_ids = get_pinned_version_ids(template_id=locked_template.id)

        default_version = _select_default(live_versions)
        diffs = differing_graded_fields(locked_template, default_version)
        if counts_as_differing(diffs):
            real_before = _real_diffs(diffs)
            real_after = _remaining_real_diffs_after_snapshot(locked_template)
            if not (set(real_before) - set(real_after)):
                unalignable = True
                unalignable_fields = real_before
            else:
                _create_aligned_version(
                    locked_template,
                    previous_default_version_id=default_version.id,
                )
                aligned = True
                aligned_fields = real_before
                if real_after:
                    unalignable = True
                    unalignable_fields = real_after
        elif diffs == [SAVE_ADDED_MODEL_KEY]:
            save_only = True

        for version in live_versions:
            updates = _plan_version_fills(
                locked_template, version, is_pinned=(version.id in pinned_ids)
            )
            if not updates:
                continue
            for field_name, val in updates.items():
                setattr(version, field_name, val)
            version.save(update_fields=[*updates.keys(), "updated_at"])
            filled_count += 1
            for field_name in updates:
                filled_field_counts[field_name] += 1

    return {
        "aligned": aligned,
        "aligned_fields": aligned_fields,
        "save_only": save_only,
        "unalignable": unalignable,
        "unalignable_fields": unalignable_fields,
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
    own transaction locked with ``SELECT ... FOR UPDATE``. Returns counts only
    (no template or version IDs).
    """
    target_uuid: uuid.UUID | None = None
    if template_id is not None:
        try:
            target_uuid = uuid.UUID(str(template_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError(f"Invalid template_id UUID: {template_id!r}") from exc
        if not EvalTemplate.all_objects.filter(pk=target_uuid).exists():
            raise ValueError(f"EvalTemplate {target_uuid} not found")

    pinned_before = get_pinned_version_ids(template_id=target_uuid)
    holes_before = count_kept_from_row_holes(
        pinned_version_ids=pinned_before,
        template_id=target_uuid,
    )
    pinned_blanks_before = count_pinned_blanks(
        pinned_version_ids=pinned_before,
        template_id=target_uuid,
    )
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
    aligned_count = 0
    aligned_count_per_field: Counter[str] = Counter()
    filled_count = 0
    filled_count_per_field: Counter[str] = Counter()
    save_only_count = 0
    unalignable_count = 0
    unalignable_count_per_field: Counter[str] = Counter()
    error_count = 0
    error_count_per_type: Counter[str] = Counter()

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
            al, fl, so, un = _evaluate_template_readonly(
                template,
                pinned_version_ids=pinned_before,
                aligned_count_per_field=aligned_count_per_field,
                filled_count_per_field=filled_count_per_field,
                unalignable_count_per_field=unalignable_count_per_field,
            )
            aligned_count += al
            filled_count += fl
            save_only_count += so
            unalignable_count += un
        holes_after = None
        pinned_blanks_after = None
    else:
        for row in _iter_chunks(eligible_qs.values("id")):
            templates_scanned += 1
            template_pk = row["id"]
            try:
                outcome = _align_single_template_write(template_pk)
            except Exception as exc:
                error_type = type(exc).__name__
                logger.warning(
                    "eval_version_alignment_failed",
                    template_id=str(template_pk),
                    error_type=error_type,
                    exc_info=True,
                )
                error_count += 1
                error_count_per_type[error_type] += 1
                continue

            if outcome["aligned"]:
                aligned_count += 1
                for field_name in outcome["aligned_fields"]:
                    aligned_count_per_field[field_name] += 1
            if outcome["save_only"]:
                save_only_count += 1
            if outcome["unalignable"]:
                unalignable_count += 1
                for field_name in outcome["unalignable_fields"]:
                    unalignable_count_per_field[field_name] += 1
            filled_count += outcome["filled_count"]
            filled_count_per_field.update(outcome["filled_field_counts"])

        pinned_after = get_pinned_version_ids(template_id=target_uuid)
        holes_after = count_kept_from_row_holes(
            pinned_version_ids=pinned_after,
            template_id=target_uuid,
        )
        pinned_blanks_after = count_pinned_blanks(
            pinned_version_ids=pinned_after,
            template_id=target_uuid,
        )

    return {
        "mode": "write" if write else "dry_run",
        "templates_scanned": templates_scanned,
        "templates_aligned": {
            "count": aligned_count,
            "count_per_field": dict(sorted(aligned_count_per_field.items())),
        },
        "versions_filled": {
            "count": filled_count,
            "count_per_field": dict(sorted(filled_count_per_field.items())),
        },
        "holes_before": holes_before,
        "holes_after": holes_after,
        "pinned_blanks_before": pinned_blanks_before,
        "pinned_blanks_after": pinned_blanks_after,
        "skipped_save_model_key_only": {
            "count": save_only_count,
        },
        "skipped_counts": skipped_counts,
        "unalignable_templates": {
            "count": unalignable_count,
            "count_per_field": dict(sorted(unalignable_count_per_field.items())),
        },
        "errors": {
            "count": error_count,
            "count_per_type": dict(sorted(error_count_per_type.items())),
        },
    }


def format_alignment_report(result: dict[str, Any]) -> str:
    """Format the alignment pass summary into plain text (counts only, no IDs)."""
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

    pbb = result["pinned_blanks_before"]
    lines.append(f"pinned_blanks_before (total={pbb['total']})")
    lines.extend(format_pinned_blanks(pbb, indent="   "))

    pba = result["pinned_blanks_after"]
    if pba is not None:
        lines.append(f"pinned_blanks_after (total={pba['total']})")
        lines.extend(format_pinned_blanks(pba, indent="   "))

    unalignable = result["unalignable_templates"]
    if unalignable["count"]:
        lines.append(f"unalignable_templates: count={unalignable['count']}")
        if unalignable["count_per_field"]:
            per_field = ", ".join(
                f"{k}={v}" for k, v in unalignable["count_per_field"].items()
            )
            lines.append(f"   count_per_field: {per_field}")

    errs = result["errors"]
    if errs["count"]:
        lines.append(f"errors: count={errs['count']}")
        if errs["count_per_type"]:
            per_type = ", ".join(f"{k}={v}" for k, v in errs["count_per_type"].items())
            lines.append(f"   count_per_type: {per_type}")

    return "\n".join(lines)
