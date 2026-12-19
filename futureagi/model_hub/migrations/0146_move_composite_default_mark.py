"""Move a composite evaluator's default mark upward to the version that grades."""

import json
import logging
import math

from django.db import migrations, transaction


def version_equals_what_grades(parent, version, live_links) -> bool:
    """Return True iff ``version`` matches what currently grades for ``parent``."""
    snapshot = version.config_snapshot
    if not isinstance(snapshot, dict):
        return False

    children = snapshot.get("children")
    if not isinstance(children, list) or not children:
        return False

    if not live_links:
        return False
    live_by_child_id = {str(link.child_id): link for link in live_links}
    if len(live_by_child_id) != len(live_links) or len(children) != len(
        live_by_child_id
    ):
        return False

    seen_child_ids: set[str] = set()
    for entry in children:
        if not isinstance(entry, dict):
            return False

        child_id = entry.get("child_id")
        if not isinstance(child_id, str) or not child_id or child_id in seen_child_ids:
            return False
        seen_child_ids.add(child_id)

        link = live_by_child_id.get(child_id)
        if link is None:
            return False

        if "order" not in entry:
            return False
        snap_order = entry["order"]
        if isinstance(snap_order, bool) or not isinstance(snap_order, int):
            return False
        if snap_order != link.order:
            return False

        if "weight" in entry:
            snap_weight = entry["weight"]
            if isinstance(snap_weight, bool) or not isinstance(
                snap_weight, (int, float)
            ):
                return False
        else:
            snap_weight = 1.0
        try:
            snap_f = float(snap_weight)
            link_f = float(link.weight)
        except (TypeError, ValueError, OverflowError):
            return False
        if not (math.isfinite(snap_f) and math.isfinite(link_f)) or snap_f != link_f:
            return False

        if "config" in entry:
            snap_config = entry["config"]
            if not isinstance(snap_config, dict):
                return False
        else:
            snap_config = {}
        link_config = {} if link.config is None else link.config
        if not isinstance(link_config, dict):
            return False
        # Canonical JSON distinguishes bool from int (True != 1) and rejects NaN/Inf.
        try:
            if json.dumps(snap_config, sort_keys=True, allow_nan=False) != json.dumps(
                link_config, sort_keys=True, allow_nan=False
            ):
                return False
        except (TypeError, ValueError, OverflowError):
            return False

        if "pinned_version_id" in entry:
            snap_pin = entry["pinned_version_id"]
            if snap_pin is not None and not isinstance(snap_pin, str):
                return False
        else:
            snap_pin = None
        link_pin = (
            None if link.pinned_version_id is None else str(link.pinned_version_id)
        )
        if snap_pin != link_pin:
            return False

    if "aggregation_enabled" in snapshot:
        snap_agg_enabled = snapshot["aggregation_enabled"]
        if (
            not isinstance(snap_agg_enabled, bool)
            or snap_agg_enabled is not parent.aggregation_enabled
        ):
            return False

    if "aggregation_function" in snapshot:
        snap_agg_function = snapshot["aggregation_function"]
        if (
            not isinstance(snap_agg_function, str)
            or snap_agg_function != parent.aggregation_function
        ):
            return False

    if "composite_child_axis" in snapshot:
        snap_axis = snapshot["composite_child_axis"]
        if snap_axis is not None and not isinstance(snap_axis, str):
            return False
        if (snap_axis or "") != (parent.composite_child_axis or ""):
            return False

    if version.pass_threshold is not None:
        if isinstance(version.pass_threshold, bool) or not isinstance(
            version.pass_threshold, (int, float)
        ):
            return False
        if (
            parent.pass_threshold is None
            or isinstance(parent.pass_threshold, bool)
            or not isinstance(parent.pass_threshold, (int, float))
        ):
            return False
        try:
            v_thresh = float(version.pass_threshold)
            p_thresh = float(parent.pass_threshold)
        except (TypeError, ValueError, OverflowError):
            return False
        if (
            not (math.isfinite(v_thresh) and math.isfinite(p_thresh))
            or v_thresh != p_thresh
        ):
            return False

    return True


def move_composite_default_mark(apps, schema_editor):
    EvalTemplate = apps.get_model("model_hub", "EvalTemplate")
    EvalTemplateVersion = apps.get_model("model_hub", "EvalTemplateVersion")
    CompositeEvalChild = apps.get_model("model_hub", "CompositeEvalChild")
    alias = schema_editor.connection.alias

    # Deterministic PK order keeps iteration and audit logs reproducible.
    composite_ids = list(
        EvalTemplate._base_manager.using(alias)
        .filter(template_type="composite", owner="user", deleted=False)
        .order_by("pk")
        .values_list("pk", flat=True)
    )

    moved: list[dict] = []
    already_true = 0
    no_version_equals: list[str] = []
    could_not_be_compared: list[str] = []

    def _safe_equals(parent, version, live_links) -> bool | None:
        try:
            return version_equals_what_grades(parent, version, live_links)
        except Exception:
            could_not_be_compared.append(str(version.pk))
            return None

    try:
        for composite_id in composite_ids:
            move_entry: dict | None = None
            with transaction.atomic(using=alias):
                if schema_editor.connection.vendor == "postgresql":
                    with schema_editor.connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '20s'")

                # _base_manager avoids workspace outer joins that Postgres refuses to lock.
                parent = (
                    EvalTemplate._base_manager.using(alias)
                    .select_for_update(no_key=True)
                    .filter(
                        pk=composite_id,
                        template_type="composite",
                        owner="user",
                        deleted=False,
                    )
                    .only(
                        "pk",
                        "aggregation_enabled",
                        "aggregation_function",
                        "composite_child_axis",
                        "pass_threshold",
                    )
                    .order_by()
                    .first()
                )
                if parent is None:
                    continue

                versions = list(
                    EvalTemplateVersion._base_manager.using(alias)
                    .filter(eval_template_id=parent.pk, deleted=False)
                    .only(
                        "pk",
                        "version_number",
                        "is_default",
                        "config_snapshot",
                        "pass_threshold",
                    )
                    .order_by("-version_number", "-pk")
                )
                marked = next((v for v in versions if v.is_default), None)
                if marked is None:
                    continue

                live_links = list(
                    CompositeEvalChild._base_manager.using(alias)
                    .filter(parent_id=parent.pk, deleted=False)
                    .only(
                        "pk",
                        "child_id",
                        "order",
                        "weight",
                        "config",
                        "pinned_version_id",
                    )
                    .order_by("order", "pk")
                )

                marked_eq = _safe_equals(parent, marked, live_links)
                if marked_eq is True:
                    already_true += 1
                    continue
                if marked_eq is None:
                    continue

                target = None
                for candidate in versions:
                    if candidate.version_number <= marked.version_number:
                        continue
                    cand_eq = _safe_equals(parent, candidate, live_links)
                    if cand_eq is True:
                        target = candidate
                        break
                    if cand_eq is None:
                        target = None
                        break
                if target is None:
                    no_version_equals.append(str(parent.pk))
                    continue

                # Clear old mark before setting new one for unique_default_version_per_template.
                EvalTemplateVersion._base_manager.using(alias).filter(
                    pk=marked.pk
                ).update(is_default=False)
                EvalTemplateVersion._base_manager.using(alias).filter(
                    pk=target.pk
                ).update(is_default=True)
                move_entry = {
                    "composite_id": str(parent.pk),
                    "old_version_id": str(marked.pk),
                    "old_version_number": marked.version_number,
                    "new_version_id": str(target.pk),
                    "new_version_number": target.version_number,
                }
            if move_entry is not None:
                moved.append(move_entry)
    finally:
        result = {
            "moved_count": len(moved),
            "already_true_count": already_true,
            "no_version_equals_count": len(no_version_equals),
            "moved": moved,
            "no_version_equals": no_version_equals,
            "could_not_be_compared": could_not_be_compared,
        }
        logging.getLogger(__name__).warning(
            "move_composite_default_mark: %s",
            json.dumps(result, sort_keys=True),
        )
    return result


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:model_hub_evaltemplate",
        "postgres:model_hub_eval_template_version",
        "postgres:model_hub_composite_eval_child",
    ],
    "mitigation": (
        "Non-atomic migration (atomic=False) iterating user composite templates "
        "in PK order with one short transaction.atomic() per composite, "
        "SET LOCAL lock_timeout='20s', and select_for_update(no_key=True) on "
        "the parent row before flipping is_default; strictly idempotent, "
        "fails closed on malformed snapshots, propagates 55P03 lock timeout, "
        "and uses a no-op reverse to preserve live writes."
    ),
    "reviewer": "khushalsonawat",
    "review": (
        "https://github.com/future-agi/future-agi/pull/12414#discussion_r4986738424"
    ),
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("model_hub", "0145_automation_rule_destinations_and_receipts"),
    ]

    operations = [
        migrations.RunPython(
            move_composite_default_mark,
            reverse_code=migrations.RunPython.noop,
            atomic=False,
        ),
    ]
