"""What a re-score found: the same rows of a change explanation's eval,
scored with the version before its change and the version after.

It is read with the explanation, never saved into its snapshot: the run's
answers land as they come, so the page sees them grow until the run is done.
Two reads, bounded by the re-score's sample (``rescore.SAMPLE_PER_WINDOW``
rows a side, one answer a row from each version).

- ``scores``: each side's mean under each version, over the rows both
  versions answered, so the two read the same rows.
- ``days``: the same per UTC day of the rows, the two "rulers" the page
  draws over the explanation's days.
- ``split``: the reported change (the new version after the onset against
  the old one before it) in two parts that add up to it on the sample: the
  eval's own part, the new version against the old on the rows after the
  onset, and the rows' part, the old version after against before.
"""

from __future__ import annotations

import math
from datetime import datetime

from tracer.models.eval_task import EvalTaskStatus
from tracer.models.instant_eval import InstantEvalAnswer
from tracer.models.why import COMPLETED, FAILED, RUNNING, WhyRescore
from tracer.services.why import lanes, rescore

PASS_FAIL = "PASS_FAIL"
SCORE = "SCORE"
# The labels a pass/fail eval answers with, either way, in any case.
PASS_LABELS = frozenset({"passed", "pass", "true", "yes", "1"})
FAIL_LABELS = frozenset({"failed", "fail", "false", "no", "0"})
UNNAMED = "Eval"


def value_of(label, output) -> float | None:
    """An answer as the explanation's series reads the eval: 100 for a pass
    and 0 for a fail, or a score in percent (a score of 0.8 is 80). None for
    no answer (an error, a skip, a row still pending) or one it cannot read."""
    text = str(label or "").strip()
    if not text or text.startswith("__"):
        return None
    if output == PASS_FAIL:
        low = text.casefold()
        if low in PASS_LABELS:
            return 100.0
        if low in FAIL_LABELS:
            return 0.0
        return None
    try:
        found = float(text)
    except ValueError:
        return None
    return found * 100 if math.isfinite(found) else None


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _version(rescore_row: WhyRescore, version) -> dict:
    config = rescore_row.custom_eval_config
    template = getattr(config, "eval_template", None)
    name = getattr(config, "name", "") or getattr(template, "name", "") or UNNAMED
    number = getattr(version, "version_number", None)
    return {
        "label": f"{name} v{number}" if number else name,
        "version": number,
    }


def _status(rescore_row: WhyRescore, answered: int, expected: int) -> str:
    """Failed when the re-score or its run failed; completed once its run is
    done or every row is answered by both versions; running otherwise."""
    task = rescore_row.eval_task
    if rescore_row.status == FAILED or (
        task is not None and task.status == EvalTaskStatus.FAILED
    ):
        return FAILED
    done = task is not None and task.status == EvalTaskStatus.COMPLETED
    if rescore_row.status == COMPLETED or done or (expected and answered >= expected):
        return COMPLETED
    return RUNNING


def read(rescore_row: WhyRescore, output) -> dict:
    """The re-score's state and what it found so far (see the module)."""
    windows = rescore_row.windows or {}
    side_of: dict[str, str] = {}
    rows = {}
    for side in rescore.SIDES:
        ids = [str(i) for i in (windows.get(side) or {}).get("row_ids") or []]
        rows[side] = len(ids)
        side_of.update({row_id: side for row_id in ids})
    copies = {
        str(rescore_row.old_config_id): rescore.OLD,
        str(rescore_row.new_config_id): rescore.NEW,
    }
    found: dict[str, dict] = {}
    if rescore_row.eval_task_id and rescore_row.old_config_id:
        answers = InstantEvalAnswer.objects.filter(
            task_id=rescore_row.eval_task_id,
            config_id__in=[rescore_row.old_config_id, rescore_row.new_config_id],
        ).values_list("row__row_id", "row__time", "config_id", "label")
        for row_id, at, config_id, label in answers:
            copy = copies.get(str(config_id))
            side = side_of.get(str(row_id))
            value = value_of(label, output)
            if copy is None or side is None or value is None:
                continue
            entry = found.setdefault(str(row_id), {"side": side, "at": at})
            entry[copy] = value
    both = [e for e in found.values() if rescore.OLD in e and rescore.NEW in e]
    expected = sum(rows.values())
    scores = {}
    for side in rescore.SIDES:
        these = [e for e in both if e["side"] == side]
        scores[side] = {
            rescore.OLD: _mean([e[rescore.OLD] for e in these]),
            rescore.NEW: _mean([e[rescore.NEW] for e in these]),
            "n": len(these),
        }
    by_day: dict[datetime, list[dict]] = {}
    for entry in both:
        if isinstance(entry["at"], datetime):
            day = lanes.utc(entry["at"]).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            by_day.setdefault(day, []).append(entry)
    days = [
        {
            "t": day.isoformat(),
            rescore.OLD: _mean([e[rescore.OLD] for e in entries]),
            rescore.NEW: _mean([e[rescore.NEW] for e in entries]),
            "n": len(entries),
        }
        for day, entries in sorted(by_day.items())
    ]
    before, after = scores[rescore.BEFORE], scores[rescore.AFTER]
    split = None
    if None not in (before[rescore.OLD], after[rescore.OLD], after[rescore.NEW]):
        split = {
            "eval": after[rescore.NEW] - after[rescore.OLD],
            "rows": after[rescore.OLD] - before[rescore.OLD],
            "reported": after[rescore.NEW] - before[rescore.OLD],
        }
    status = _status(rescore_row, len(both), expected)
    return {
        "id": str(rescore_row.id),
        "status": status,
        "error": rescore_row.error if status == FAILED else "",
        "unit": rescore_row.unit,
        rescore.OLD: _version(rescore_row, rescore_row.old_version),
        rescore.NEW: _version(rescore_row, rescore_row.new_version),
        "rows": rows,
        "answered": len(both),
        "windows": {
            side: {
                "start": (windows.get(side) or {}).get("start"),
                "end": (windows.get(side) or {}).get("end"),
            }
            for side in rescore.SIDES
        },
        "scores": scores,
        "days": days,
        "split": split,
    }


def latest(explanation) -> dict | None:
    """The explanation's newest re-score, as ``read`` gives it, or None."""
    found = (
        WhyRescore.no_workspace_objects.filter(explanation_id=explanation.pk)
        .select_related(
            "old_version",
            "new_version",
            "eval_task",
            "custom_eval_config__eval_template",
        )
        .order_by("-created_at")
        .first()
    )
    if found is None:
        return None
    metric = (explanation.request or {}).get("metric") or {}
    return read(found, str(metric.get("output") or "").upper())
