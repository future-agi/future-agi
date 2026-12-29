import uuid
from collections import Counter

from django.db.models import Count, Exists, OuterRef, Q

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    SAVE_ADDED_MODEL_KEY,
    VERSION_SNAPSHOT_FIELDS,
    counts_as_differing,
    differing_graded_fields,
    recover_version_field_from_config,
    resolve_version_model,
)
from simulate.models.ask import SimulateAsk

_SNAPSHOT_HOLE_FIELDS: tuple[str, ...] = tuple(
    snap.name for snap in VERSION_SNAPSHOT_FIELDS
)
_CHUNK_SIZE = 500


def _iter_chunks(qs, *, pk_field: str = "id", chunk_size: int = _CHUNK_SIZE):
    # Keyset pagination keeps memory bounded without server-side cursors
    # (which emit DECLARE/FETCH and break under PgBouncer transaction pooling).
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


def _normalize_uuid(raw) -> str | None:
    if raw is None:
        return None
    try:
        return str(uuid.UUID(str(raw)))
    except (ValueError, TypeError, AttributeError):
        return None


def classify_blank_fields(
    template: EvalTemplate,
    version: EvalTemplateVersion,
) -> tuple[list[str], list[str]]:
    """Split blank ``config_snapshot`` / ``criteria`` into fillable vs empty-on-row-too."""
    row_has_value: list[str] = []
    row_is_empty_too: list[str] = []

    if not version.config_snapshot:
        if isinstance(template.config, dict) and template.config:
            row_has_value.append("config_snapshot")
        else:
            row_is_empty_too.append("config_snapshot")

    if not version.criteria:
        if template.criteria:
            row_has_value.append("criteria")
        else:
            row_is_empty_too.append("criteria")

    return row_has_value, row_is_empty_too


def _binding_config_overrides(binding_config) -> tuple[bool, bool]:
    cfg = binding_config if isinstance(binding_config, dict) else {}
    run_cfg = cfg.get("run_config")
    run_cfg = run_cfg if isinstance(run_cfg, dict) else {}
    sets_model = bool(cfg.get("model")) or bool(run_cfg.get("model"))
    sets_pass_threshold = (
        cfg.get("pass_threshold") is not None
        or run_cfg.get("pass_threshold") is not None
    )
    return sets_model, sets_pass_threshold


def _record_blank_candidate(
    candidates: dict,
    template: EvalTemplate,
    version: EvalTemplateVersion,
    reason: str,
) -> None:
    row_has_value, row_is_empty_too = classify_blank_fields(template, version)
    if not row_has_value and not row_is_empty_too:
        return
    present = set(row_has_value) | set(row_is_empty_too)
    ordered_fields = [f for f in ("config_snapshot", "criteria") if f in present]
    entry = candidates.get(version.id)
    if entry is None:
        candidates[version.id] = {
            "version_id": str(version.id),
            "template_id": str(version.eval_template_id),
            "reasons": [reason],
            "fields": ordered_fields,
            "row_has_value": row_has_value,
            "row_is_empty_too": row_is_empty_too,
        }
    elif reason not in entry["reasons"]:
        entry["reasons"].append(reason)


def classify_kept_from_row_holes(
    template: EvalTemplate,
    version: EvalTemplateVersion,
) -> tuple[list[str], list[str]]:
    """Split a version's kept-from-row holes into fillable vs empty-on-row-too."""
    row_has_value: list[str] = []
    row_is_empty_too: list[str] = []

    if not version.model:
        if resolve_version_model(version) or template.model:
            row_has_value.append("model")
        else:
            row_is_empty_too.append("model")

    for field_name in _SNAPSHOT_HOLE_FIELDS:
        if getattr(version, field_name) is None:
            found, recovered = recover_version_field_from_config(version, field_name)
            if found:
                if recovered is not None:
                    row_has_value.append(field_name)
            elif getattr(template, field_name) is not None:
                row_has_value.append(field_name)
            else:
                row_is_empty_too.append(field_name)

    return row_has_value, row_is_empty_too


def _empty_hole_bucket() -> dict:
    return {
        "default": 0,
        "pinned": 0,
        "other": 0,
        "count_per_field": Counter(),
    }


def _finalize_hole_bucket(bucket: dict) -> dict:
    return {
        "total": bucket["default"] + bucket["pinned"] + bucket["other"],
        "default": bucket["default"],
        "pinned": bucket["pinned"],
        "other": bucket["other"],
        "count_per_field": dict(sorted(bucket["count_per_field"].items())),
    }


def _empty_blank_split_bucket() -> dict:
    return {
        "default": 0,
        "pinned": 0,
        "count_per_field": Counter(),
    }


def _finalize_blank_split_bucket(bucket: dict) -> dict:
    return {
        "total": bucket["default"] + bucket["pinned"],
        "default": bucket["default"],
        "pinned": bucket["pinned"],
        "count_per_field": dict(sorted(bucket["count_per_field"].items())),
    }


def _empty_pinned_blank_bucket() -> dict:
    return {
        "total": 0,
        "count_per_field": Counter(),
    }


def _finalize_pinned_blank_bucket(bucket: dict) -> dict:
    return {
        "total": bucket["total"],
        "count_per_field": dict(sorted(bucket["count_per_field"].items())),
    }


def _live_pinned_bindings_qs(*, template_id: uuid.UUID | None = None):
    qs = (
        UserEvalMetric.no_workspace_objects.filter(
            deleted=False,
            column_deleted=False,
            dataset__deleted=False,
            pinned_version__isnull=False,
            pinned_version__deleted=False,
            pinned_version__eval_template__deleted=False,
            template__deleted=False,
        )
        .exclude(template__template_type=COMPOSITE)
        .exclude(pinned_version__eval_template__template_type=COMPOSITE)
    )
    if template_id is not None:
        qs = qs.filter(pinned_version__eval_template_id=template_id)
    return qs


def _live_pinned_children_qs(*, template_id: uuid.UUID | None = None):
    qs = (
        CompositeEvalChild.no_workspace_objects.filter(
            deleted=False,
            parent__deleted=False,
            pinned_version__isnull=False,
            pinned_version__deleted=False,
            pinned_version__eval_template__deleted=False,
            child__deleted=False,
        )
        .exclude(child__template_type=COMPOSITE)
        .exclude(pinned_version__eval_template__template_type=COMPOSITE)
    )
    if template_id is not None:
        qs = qs.filter(pinned_version__eval_template_id=template_id)
    return qs


def get_pinned_version_ids(*, template_id: uuid.UUID | None = None) -> set[uuid.UUID]:
    """Return live pinned version IDs on single templates of any owner."""
    pinned_version_ids: set[uuid.UUID] = set()
    for row in _iter_chunks(
        _live_pinned_bindings_qs(template_id=template_id).values(
            "id", "pinned_version_id"
        )
    ):
        pinned_version_ids.add(row["pinned_version_id"])

    for row in _iter_chunks(
        _live_pinned_children_qs(template_id=template_id).values(
            "id", "pinned_version_id"
        )
    ):
        pinned_version_ids.add(row["pinned_version_id"])

    return pinned_version_ids


def count_pinned_blanks(
    *,
    pinned_version_ids: set[uuid.UUID] | None = None,
    template_id: uuid.UUID | None = None,
) -> dict:
    """Count blank config_snapshot/criteria on pinned live versions of single user templates.

    Returns counts only (no ids), split into ``row_has_value`` and
    ``row_is_empty_too``. A version with both kinds counts under
    ``row_has_value``. Read-only (SELECT queries only).
    """
    if pinned_version_ids is None:
        pinned_version_ids = get_pinned_version_ids(template_id=template_id)

    overall = _empty_pinned_blank_bucket()
    row_has_value = _empty_pinned_blank_bucket()
    row_is_empty_too = _empty_pinned_blank_bucket()

    if pinned_version_ids:
        sorted_ids = sorted(pinned_version_ids)
        for offset in range(0, len(sorted_ids), _CHUNK_SIZE):
            batch_ids = sorted_ids[offset : offset + _CHUNK_SIZE]
            qs = (
                EvalTemplateVersion.objects.filter(
                    id__in=batch_ids,
                    deleted=False,
                    eval_template__deleted=False,
                    eval_template__owner=OwnerChoices.USER.value,
                )
                .exclude(eval_template__template_type=COMPOSITE)
                .select_related("eval_template")
                .only(
                    "id",
                    "config_snapshot",
                    "criteria",
                    "eval_template__id",
                    "eval_template__config",
                    "eval_template__criteria",
                )
            )
            if template_id is not None:
                qs = qs.filter(eval_template_id=template_id)
            for version in qs:
                fillable, empty_too = classify_blank_fields(
                    version.eval_template, version
                )
                if not fillable and not empty_too:
                    continue
                overall["total"] += 1
                if fillable:
                    row_has_value["total"] += 1
                else:
                    row_is_empty_too["total"] += 1
                for field_name in fillable:
                    overall["count_per_field"][field_name] += 1
                    row_has_value["count_per_field"][field_name] += 1
                for field_name in empty_too:
                    overall["count_per_field"][field_name] += 1
                    row_is_empty_too["count_per_field"][field_name] += 1

    result = _finalize_pinned_blank_bucket(overall)
    result["row_has_value"] = _finalize_pinned_blank_bucket(row_has_value)
    result["row_is_empty_too"] = _finalize_pinned_blank_bucket(row_is_empty_too)
    return result


def format_pinned_blanks(section: dict, *, indent: str = "   ") -> list[str]:
    """Format pinned blank counts for single user templates (counts only)."""
    lines: list[str] = []
    if section["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in section["count_per_field"].items())
        lines.append(f"{indent}count_per_field: {per_field}")

    rhv = section["row_has_value"]
    lines.append(f"{indent}row_has_value (total={rhv['total']})")
    if rhv["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in rhv["count_per_field"].items())
        lines.append(f"{indent}  count_per_field: {per_field}")

    empty_too = section["row_is_empty_too"]
    lines.append(
        f"{indent}row_is_empty_too (not fillable) (total={empty_too['total']})"
    )
    if empty_too["count_per_field"]:
        per_field = ", ".join(
            f"{k}={v}" for k, v in empty_too["count_per_field"].items()
        )
        lines.append(f"{indent}  count_per_field: {per_field}")

    return lines


def count_kept_from_row_holes(
    *,
    default_version_ids: set | None = None,
    pinned_version_ids: set | None = None,
    template_id: uuid.UUID | None = None,
) -> dict:
    """Count kept-from-row holes on live versions of single user templates.

    Returns counts only (no ids), keeping total/default/pinned/other and
    count_per_field alongside the split into ``row_has_value`` and
    ``row_is_empty_too``. A version with both kinds counts under
    ``row_has_value``. Read-only (SELECT queries only).
    """
    if default_version_ids is None:
        best_by_template: dict[uuid.UUID, tuple[bool, int, uuid.UUID]] = {}
        versions_for_default = EvalTemplateVersion.objects.filter(
            deleted=False,
            eval_template__deleted=False,
            eval_template__owner=OwnerChoices.USER.value,
        ).exclude(eval_template__template_type=COMPOSITE)
        if template_id is not None:
            versions_for_default = versions_for_default.filter(
                eval_template_id=template_id
            )
        for row in _iter_chunks(
            versions_for_default.values(
                "id", "eval_template_id", "is_default", "version_number"
            )
        ):
            tid = row["eval_template_id"]
            cand = (bool(row["is_default"]), row["version_number"], row["id"])
            prev = best_by_template.get(tid)
            if prev is None or (cand[0], cand[1]) > (prev[0], prev[1]):
                best_by_template[tid] = cand
        default_version_ids = {entry[2] for entry in best_by_template.values()}

    if pinned_version_ids is None:
        pinned_version_ids = get_pinned_version_ids(template_id=template_id)

    overall = _empty_hole_bucket()
    row_has_value = _empty_hole_bucket()
    row_is_empty_too = _empty_hole_bucket()

    live_user_versions = (
        EvalTemplateVersion.objects.filter(
            deleted=False,
            eval_template__deleted=False,
            eval_template__owner=OwnerChoices.USER.value,
        )
        .exclude(eval_template__template_type=COMPOSITE)
        .select_related("eval_template")
        .only(
            "id",
            "model",
            "config_snapshot",
            *_SNAPSHOT_HOLE_FIELDS,
            "eval_template__id",
            "eval_template__model",
            *(f"eval_template__{f}" for f in _SNAPSHOT_HOLE_FIELDS),
        )
    )
    if template_id is not None:
        live_user_versions = live_user_versions.filter(eval_template_id=template_id)

    for version in _iter_chunks(live_user_versions):
        fillable, empty_too = classify_kept_from_row_holes(
            version.eval_template, version
        )
        if not fillable and not empty_too:
            continue

        if version.id in default_version_ids:
            role_key = "default"
        elif version.id in pinned_version_ids:
            role_key = "pinned"
        else:
            role_key = "other"

        overall[role_key] += 1
        if fillable:
            row_has_value[role_key] += 1
        else:
            row_is_empty_too[role_key] += 1

        for field_name in fillable:
            overall["count_per_field"][field_name] += 1
            row_has_value["count_per_field"][field_name] += 1
        for field_name in empty_too:
            overall["count_per_field"][field_name] += 1
            row_is_empty_too["count_per_field"][field_name] += 1

    result = _finalize_hole_bucket(overall)
    result["row_has_value"] = _finalize_hole_bucket(row_has_value)
    result["row_is_empty_too"] = _finalize_hole_bucket(row_is_empty_too)
    return result


def format_kept_from_row_holes(section: dict, *, indent: str = "   ") -> list[str]:
    """Format kept-from-row hole counts (both split blocks, counts only)."""
    lines: list[str] = []
    if section["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in section["count_per_field"].items())
        lines.append(f"{indent}count_per_field: {per_field}")

    rhv = section["row_has_value"]
    lines.append(
        f"{indent}row_has_value (total={rhv['total']}, "
        f"default={rhv['default']}, pinned={rhv['pinned']}, other={rhv['other']})"
    )
    if rhv["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in rhv["count_per_field"].items())
        lines.append(f"{indent}  count_per_field: {per_field}")

    empty_too = section["row_is_empty_too"]
    lines.append(
        f"{indent}row_is_empty_too (not fillable) (total={empty_too['total']}, "
        f"default={empty_too['default']}, pinned={empty_too['pinned']}, "
        f"other={empty_too['other']})"
    )
    if empty_too["count_per_field"]:
        per_field = ", ".join(
            f"{k}={v}" for k, v in empty_too["count_per_field"].items()
        )
        lines.append(f"{indent}  count_per_field: {per_field}")

    return lines


def build_report() -> dict:
    """Build a read-only report of drift between EvalTemplate rows and versions."""
    differing_items: list[dict] = []
    differing_count_per_field: Counter[str] = Counter()
    differing_template_ids: set[str] = set()
    save_model_key_only_ids: list[str] = []
    other_class_items: list[dict] = []

    default_version_ids: set = set()
    pinned_version_ids = get_pinned_version_ids()
    blank_candidates: dict = {}

    has_live_version = EvalTemplateVersion.objects.filter(
        eval_template_id=OuterRef("pk"),
        deleted=False,
    )
    single_templates_with_versions = EvalTemplate.no_workspace_objects.filter(
        Exists(has_live_version),
        deleted=False,
    ).exclude(template_type=COMPOSITE)

    for template in _iter_chunks(single_templates_with_versions):
        default_version = EvalTemplateVersion.objects.get_default(template)
        if default_version is None:
            continue

        default_version_ids.add(default_version.id)
        _record_blank_candidate(blank_candidates, template, default_version, "default")

        diffs = differing_graded_fields(template, default_version)
        if counts_as_differing(diffs):
            tid = str(template.id)
            differing_template_ids.add(tid)
            differing_items.append({"template_id": tid, "fields": diffs})
            for field_name in diffs:
                differing_count_per_field[field_name] += 1
        elif diffs == [SAVE_ADDED_MODEL_KEY]:
            save_model_key_only_ids.append(str(template.id))

        version_class = (default_version.config_snapshot or {}).get("eval_type_id")
        row_class = (template.config or {}).get("eval_type_id")
        if version_class and version_class != row_class:
            other_class_items.append(
                {
                    "template_id": str(template.id),
                    "row_eval_type_id": row_class,
                    "default_eval_type_id": version_class,
                }
            )

    # Section 3: SimulateAsk rows naming any section-1 template.
    ask_items: list[dict] = []
    running_asks = 0
    if differing_template_ids:
        asks_qs = SimulateAsk.no_workspace_objects.filter(deleted=False).only(
            "id", "status", "questions"
        )
        for ask in _iter_chunks(asks_qs):
            questions = ask.questions if isinstance(ask.questions, list) else []
            matched: list[str] = []
            seen: set[str] = set()
            for question in questions:
                if not isinstance(question, dict):
                    continue
                ask_tid = _normalize_uuid(question.get("eval_template_id"))
                if (
                    ask_tid is not None
                    and ask_tid in differing_template_ids
                    and ask_tid not in seen
                ):
                    seen.add(ask_tid)
                    matched.append(ask_tid)
            if matched:
                ask_items.append(
                    {
                        "ask_id": str(ask.id),
                        "status": ask.status,
                        "template_ids": matched,
                    }
                )
                if ask.status == SimulateAsk.Status.RUNNING:
                    running_asks += 1

    # Section 6 (and pinned sets for sections 4a / 4b): live bindings and
    # live composite children with live pinned versions on single templates.
    pin_diff_items: list[dict] = []

    bindings_qs = _live_pinned_bindings_qs().select_related(
        "template", "pinned_version", "pinned_version__eval_template"
    )
    for binding in _iter_chunks(bindings_qs):
        pin = EvalTemplateVersion.objects.resolve_for_metric(binding)
        if pin is None:
            continue
        if pin.id in pinned_version_ids:
            _record_blank_candidate(
                blank_candidates, pin.eval_template, pin, "binding_pin"
            )

        diffs = differing_graded_fields(binding.template, pin)
        if counts_as_differing(diffs):
            sets_model, sets_pass_threshold = _binding_config_overrides(binding.config)
            pin_diff_items.append(
                {
                    "kind": "binding",
                    "id": str(binding.id),
                    "template_id": str(binding.template_id),
                    "version_id": str(pin.id),
                    "fields": diffs,
                    "config_sets_model": sets_model,
                    "config_sets_pass_threshold": sets_pass_threshold,
                }
            )

    children_qs = _live_pinned_children_qs().select_related(
        "child", "pinned_version", "pinned_version__eval_template"
    )
    for child_link in _iter_chunks(children_qs):
        pin = child_link.pinned_version
        if pin is None:
            continue
        if pin.id in pinned_version_ids:
            _record_blank_candidate(
                blank_candidates, pin.eval_template, pin, "child_pin"
            )

        diffs = differing_graded_fields(child_link.child, pin)
        if counts_as_differing(diffs):
            pin_diff_items.append(
                {
                    "kind": "composite_child",
                    "id": str(child_link.id),
                    "template_id": str(child_link.child_id),
                    "version_id": str(pin.id),
                    "fields": diffs,
                }
            )

    # Section 4b: counts only (no ids) of live versions on single user-owned
    # templates with any kept-from-row hole, split into row_has_value and
    # row_is_empty_too.
    kept_from_row_holes = count_kept_from_row_holes(
        default_version_ids=default_version_ids,
        pinned_version_ids=pinned_version_ids,
    )

    # Section 7: composites with at least one live version.
    composites_qs = (
        EvalTemplate.no_workspace_objects.filter(
            deleted=False,
            template_type=COMPOSITE,
        )
        .annotate(live_versions=Count("versions", filter=Q(versions__deleted=False)))
        .filter(live_versions__gt=0)
        .values("id", "live_versions")
    )
    composite_items = [
        {
            "template_id": str(row["id"]),
            "live_versions": row["live_versions"],
        }
        for row in _iter_chunks(composites_qs)
    ]

    blank_items = list(blank_candidates.values())
    blank_row_has_value = _empty_blank_split_bucket()
    blank_row_is_empty_too = _empty_blank_split_bucket()
    for item in blank_items:
        # Pinned wins over default when a version is both, so the pinned gate
        # never misses a pinned version that also happens to be default.
        is_pinned = any(
            reason in ("binding_pin", "child_pin") for reason in item["reasons"]
        )
        role_key = "pinned" if is_pinned else "default"
        if item["row_has_value"]:
            blank_row_has_value[role_key] += 1
        else:
            blank_row_is_empty_too[role_key] += 1
        for field_name in item["row_has_value"]:
            blank_row_has_value["count_per_field"][field_name] += 1
        for field_name in item["row_is_empty_too"]:
            blank_row_is_empty_too["count_per_field"][field_name] += 1

    return {
        "templates_differing_from_default": {
            "count": len(differing_items),
            "count_per_field": dict(sorted(differing_count_per_field.items())),
            "items": differing_items,
        },
        "differing_only_by_save_model_key": {
            "count": len(save_model_key_only_ids),
            "template_ids": save_model_key_only_ids,
        },
        "asks_on_differing_templates": {
            "count": len(ask_items),
            "running_count": running_asks,
            "items": ask_items,
        },
        "versions_that_blank": {
            "count": len(blank_items),
            "row_has_value": _finalize_blank_split_bucket(blank_row_has_value),
            "row_is_empty_too": _finalize_blank_split_bucket(blank_row_is_empty_too),
            "items": blank_items,
        },
        "versions_with_a_kept_from_row_hole": kept_from_row_holes,
        "default_names_another_class": {
            "count": len(other_class_items),
            "items": other_class_items,
        },
        "pins_that_differ_from_the_row": {
            "count": len(pin_diff_items),
            "items": pin_diff_items,
        },
        "composites": {
            "count": len(composite_items),
            "items": composite_items,
        },
    }


def format_report(report: dict) -> str:
    """Format the drift report dict into numbered plain-text sections."""
    lines: list[str] = []

    sec1 = report["templates_differing_from_default"]
    lines.append(f"1. templates_differing_from_default (count={sec1['count']})")
    if sec1["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in sec1["count_per_field"].items())
        lines.append(f"   count_per_field: {per_field}")
    for item in sec1["items"]:
        lines.append(
            f"   template_id={item['template_id']} fields={','.join(item['fields'])}"
        )

    sec2 = report["differing_only_by_save_model_key"]
    lines.append(f"2. differing_only_by_save_model_key (count={sec2['count']})")
    for tid in sec2["template_ids"]:
        lines.append(f"   template_id={tid}")

    sec3 = report["asks_on_differing_templates"]
    lines.append(
        f"3. asks_on_differing_templates (count={sec3['count']}, running={sec3['running_count']})"
    )
    for item in sec3["items"]:
        lines.append(
            f"   ask_id={item['ask_id']} status={item['status']} "
            f"template_ids={','.join(item['template_ids'])}"
        )

    sec4a = report["versions_that_blank"]
    lines.append(f"4a. versions_that_blank (count={sec4a['count']})")
    rhv4a = sec4a["row_has_value"]
    lines.append(
        f"   row_has_value (total={rhv4a['total']}, "
        f"default={rhv4a['default']}, pinned={rhv4a['pinned']})"
    )
    if rhv4a["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in rhv4a["count_per_field"].items())
        lines.append(f"     count_per_field: {per_field}")
    empty4a = sec4a["row_is_empty_too"]
    lines.append(
        f"   row_is_empty_too (not fillable) (total={empty4a['total']}, "
        f"default={empty4a['default']}, pinned={empty4a['pinned']})"
    )
    if empty4a["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in empty4a["count_per_field"].items())
        lines.append(f"     count_per_field: {per_field}")
    for item in sec4a["items"]:
        rhv_fields = ",".join(item["row_has_value"]) or "-"
        empty_fields = ",".join(item["row_is_empty_too"]) or "-"
        lines.append(
            f"   version_id={item['version_id']} template_id={item['template_id']} "
            f"reasons={','.join(item['reasons'])} fields={','.join(item['fields'])} "
            f"row_has_value={rhv_fields} row_is_empty_too={empty_fields}"
        )

    sec4b = report["versions_with_a_kept_from_row_hole"]
    lines.append(
        f"4b. versions_with_a_kept_from_row_hole (total={sec4b['total']}, "
        f"default={sec4b['default']}, pinned={sec4b['pinned']}, other={sec4b['other']})"
    )
    lines.extend(format_kept_from_row_holes(sec4b, indent="   "))

    sec5 = report["default_names_another_class"]
    lines.append(f"5. default_names_another_class (count={sec5['count']})")
    for item in sec5["items"]:
        lines.append(
            f"   template_id={item['template_id']} "
            f"row={item['row_eval_type_id']} default={item['default_eval_type_id']}"
        )

    sec6 = report["pins_that_differ_from_the_row"]
    lines.append(f"6. pins_that_differ_from_the_row (count={sec6['count']})")
    for item in sec6["items"]:
        base = (
            f"   kind={item['kind']} id={item['id']} "
            f"template_id={item['template_id']} version_id={item['version_id']} "
            f"fields={','.join(item['fields'])}"
        )
        if item["kind"] == "binding":
            base += (
                f" config_sets_model={item['config_sets_model']}"
                f" config_sets_pass_threshold={item['config_sets_pass_threshold']}"
            )
        lines.append(base)

    sec7 = report["composites"]
    lines.append(f"7. composites (count={sec7['count']})")
    for item in sec7["items"]:
        lines.append(
            f"   template_id={item['template_id']} live_versions={item['live_versions']}"
        )

    return "\n".join(lines)
