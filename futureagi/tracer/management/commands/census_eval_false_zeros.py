"""Census of stored eval results that showed a false zero.

    manage.py census_eval_false_zeros [--only-affected]

Before the eval-quality fix, an eval entry with no valid result (errored,
skipped, still pending or running, a late span's eval, or an empty output) was
counted as a zero: ``score_evals`` divided the sum of the valid scores by every
entry and scored an ``error`` output as 0, so an eval of a few good scores and
some failed runs read low, and an eval that only ever errored read 0.

This command reads the stored EvalLogger rows, classifies each with the fixed
rules (``tracer.utils.eval.eval_quality_value`` and
``tracer.services.eval_quality.is_not_assessed``) and prints one line per eval
(custom eval config) with its template: its rows, how many are scored, how many
are genuine zeros (a scored result of 0, which stays 0), how many showed a false
zero (no valid result, and the old reader showed 0 or nothing for it), the
false-zero rows by reason, the average the old reader showed and the average the
fixed reader shows. ``changed`` is true when the two differ. The first line
totals the census.

Reads only: every query is a SELECT, nothing is saved, no network is used, and
the stored results are never corrected. Only ids, a template name and numbers
are printed, never an output, a reason or a span attribute.
"""

from collections import Counter
from math import isfinite
from types import SimpleNamespace
from typing import Any

from django.core.management.base import BaseCommand
from django.db.models import F

import tracer.utils.eval as _eval_utils
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.services.eval_quality import is_not_assessed

eval_quality_value: Any = getattr(_eval_utils, "eval_quality_value", None)
eval_result_state: Any = getattr(_eval_utils, "eval_result_state", None)

CHUNK_SIZE = 2000
REASONS = (
    "error",
    "skipped",
    "not_assessed",
    "pending",
    "running",
    "unknown",
    "no_result",
)


def _old_value(row):
    """What the retired ``score_evals`` counted for one row.

    A number on the 0..100 scale, ``"choices"`` for a choice list, or ``None``
    when the row added nothing to the numerator (it still counted in the
    denominator).
    """
    if row.output_bool is not None:
        return 100 if row.output_bool else 0
    if row.output_float is not None:
        return min(max(row.output_float * 100, 0), 100)
    if row.output_str:
        return 0 if row.output_str.lower() in ("failed", "error") else 100
    if row.output_str_list:
        return "choices"
    return None


def _new_stats():
    return {
        "rows": 0,
        "scored": 0,
        "genuine_zero": 0,
        "false_zero": 0,
        "false_nonzero": 0,
        "reasons": Counter(),
        "old_scores": [],
        "old_choices": False,
        "new_scores": [],
    }


def _unscored_reason(row):
    if is_not_assessed(
        {
            "span_attributes": row.span_attributes,
            "status": row.status,
            "skipped_reason": row.skipped_reason,
        }
    ):
        return "not_assessed"
    state = eval_result_state(row)
    return state if state != "completed" else "no_result"


def _add_row(stats, row):
    stats["rows"] += 1
    old = _old_value(row)
    if isinstance(old, str):
        stats["old_choices"] = True
    elif old is not None:
        stats["old_scores"].append(old)

    reason = _unscored_reason(row)
    value = None if reason == "not_assessed" else eval_quality_value(row)
    if value is None:
        stats["reasons"][reason] += 1
        if old is None or old == 0:
            stats["false_zero"] += 1
        else:
            stats["false_nonzero"] += 1
        return
    stats["scored"] += 1
    if isinstance(value, list):
        return
    stats["new_scores"].append(value)
    if value == 0:
        stats["genuine_zero"] += 1


def _old_average(stats):
    if stats["old_scores"]:
        return round(sum(stats["old_scores"]) / stats["rows"], 2)
    return None if stats["old_choices"] else 0


def _new_average(stats):
    scores = [s for s in stats["new_scores"] if isfinite(s)]
    return round(sum(scores) / len(scores), 2) if scores else None


def _number(value):
    return "none" if value is None else f"{value:g}"


class Command(BaseCommand):
    help = (
        "Census of stored eval results that showed a false zero, with the "
        "recomputed average per eval and template (reads only; ids, a template "
        "name and numbers)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--only-affected",
            action="store_true",
            help="Print only the evals whose recomputed average differs.",
        )

    def handle(self, *args, **options):
        rows = (
            EvalLogger.no_workspace_objects.filter(custom_eval_config__isnull=False)
            .order_by()
            .values(
                "custom_eval_config_id",
                "status",
                "error",
                "output_str",
                "skipped_reason",
                "output_bool",
                "output_float",
                "output_str_list",
                span_attributes=F("observation_span__span_attributes"),
            )
        )
        by_config: dict[Any, Any] = {}
        for row in rows.iterator(chunk_size=CHUNK_SIZE):
            stats = by_config.setdefault(row["custom_eval_config_id"], _new_stats())
            _add_row(stats, SimpleNamespace(**row))

        names = {
            config_id: (template_id, name)
            for config_id, template_id, name in CustomEvalConfig.all_objects.filter(
                id__in=list(by_config)
            ).values_list("id", "eval_template_id", "eval_template__name")
        }

        lines = []
        affected = false_zero_rows = total_rows = 0
        for config_id, stats in sorted(
            by_config.items(), key=lambda item: (str(names.get(item[0])), str(item[0]))
        ):
            old, new = _old_average(stats), _new_average(stats)
            changed = old != new
            total_rows += stats["rows"]
            false_zero_rows += stats["false_zero"]
            affected += changed
            if options["only_affected"] and not changed:
                continue
            template_id, template_name = names.get(config_id, ("", ""))
            fields = [
                f"template_id={template_id}",
                f"config_id={config_id}",
                f"template_name={'_'.join(str(template_name).split())}",
                f"rows={stats['rows']}",
                f"scored={stats['scored']}",
                f"genuine_zero={stats['genuine_zero']}",
                f"false_zero={stats['false_zero']}",
                f"false_nonzero={stats['false_nonzero']}",
                *(f"{reason}={stats['reasons'][reason]}" for reason in REASONS),
                f"old_avg={_number(old)}",
                f"corrected_avg={_number(new)}",
                f"changed={'true' if changed else 'false'}",
            ]
            lines.append(" ".join(fields))

        self.stdout.write(
            f"evals={len(by_config)} rows={total_rows} "
            f"false_zero_rows={false_zero_rows} affected_evals={affected}"
        )
        for line in lines:
            self.stdout.write(line)
