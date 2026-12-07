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


def _blank_fields(version: EvalTemplateVersion) -> list[str]:
    fields: list[str] = []
    if not version.config_snapshot:
        fields.append("config_snapshot")
    if not version.criteria:
        fields.append("criteria")
    return fields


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
    version: EvalTemplateVersion,
    reason: str,
) -> None:
    fields = _blank_fields(version)
    if not fields:
        return
    entry = candidates.get(version.id)
    if entry is None:
        candidates[version.id] = {
            "version_id": str(version.id),
            "template_id": str(version.eval_template_id),
            "reasons": [reason],
            "fields": fields,
        }
    elif reason not in entry["reasons"]:
        entry["reasons"].append(reason)


def build_report() -> dict:
    """Build a read-only report of drift between EvalTemplate rows and versions."""
    differing_items: list[dict] = []
    differing_count_per_field: Counter[str] = Counter()
    differing_template_ids: set[str] = set()
    save_model_key_only_ids: list[str] = []
    other_class_items: list[dict] = []

    default_version_ids: set = set()
    pinned_version_ids: set = set()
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
        _record_blank_candidate(blank_candidates, default_version, "default")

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

    bindings_qs = (
        UserEvalMetric.no_workspace_objects.filter(
            deleted=False,
            column_deleted=False,
            dataset__deleted=False,
            pinned_version__isnull=False,
            pinned_version__deleted=False,
            template__deleted=False,
        )
        .exclude(template__template_type=COMPOSITE)
        .select_related("template", "pinned_version")
    )
    for binding in _iter_chunks(bindings_qs):
        pin = EvalTemplateVersion.objects.resolve_for_metric(binding)
        if pin is None:
            continue
        pinned_version_ids.add(pin.id)
        _record_blank_candidate(blank_candidates, pin, "binding_pin")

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

    children_qs = (
        CompositeEvalChild.no_workspace_objects.filter(
            deleted=False,
            parent__deleted=False,
            pinned_version__isnull=False,
            pinned_version__deleted=False,
            child__deleted=False,
        )
        .exclude(child__template_type=COMPOSITE)
        .select_related("child", "pinned_version")
    )
    for child_link in _iter_chunks(children_qs):
        pin = child_link.pinned_version
        if pin is None:
            continue
        pinned_version_ids.add(pin.id)
        _record_blank_candidate(blank_candidates, pin, "child_pin")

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
    # templates with any kept-from-row hole.
    hole_default = 0
    hole_pinned = 0
    hole_other = 0
    hole_count_per_field: Counter[str] = Counter()

    live_user_versions = (
        EvalTemplateVersion.objects.filter(
            deleted=False,
            eval_template__deleted=False,
            eval_template__owner=OwnerChoices.USER.value,
        )
        .exclude(eval_template__template_type=COMPOSITE)
        .only("id", "model", *_SNAPSHOT_HOLE_FIELDS)
    )
    for version in _iter_chunks(live_user_versions):
        holes: list[str] = []
        if not version.model:
            holes.append("model")
        for field_name in _SNAPSHOT_HOLE_FIELDS:
            if getattr(version, field_name) is None:
                holes.append(field_name)
        if not holes:
            continue
        if version.id in default_version_ids:
            hole_default += 1
        elif version.id in pinned_version_ids:
            hole_pinned += 1
        else:
            hole_other += 1
        for field_name in holes:
            hole_count_per_field[field_name] += 1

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
            "items": blank_items,
        },
        "versions_with_a_kept_from_row_hole": {
            "total": hole_default + hole_pinned + hole_other,
            "default": hole_default,
            "pinned": hole_pinned,
            "other": hole_other,
            "count_per_field": dict(sorted(hole_count_per_field.items())),
        },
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
    for item in sec4a["items"]:
        lines.append(
            f"   version_id={item['version_id']} template_id={item['template_id']} "
            f"reasons={','.join(item['reasons'])} fields={','.join(item['fields'])}"
        )

    sec4b = report["versions_with_a_kept_from_row_hole"]
    lines.append(
        f"4b. versions_with_a_kept_from_row_hole (total={sec4b['total']}, "
        f"default={sec4b['default']}, pinned={sec4b['pinned']}, other={sec4b['other']})"
    )
    if sec4b["count_per_field"]:
        per_field = ", ".join(f"{k}={v}" for k, v in sec4b["count_per_field"].items())
        lines.append(f"   count_per_field: {per_field}")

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
