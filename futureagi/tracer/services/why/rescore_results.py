"""What a re-score found: the same rows of a change explanation's eval,
scored with the version before its change and the version after.

It is read with the explanation, never saved into its snapshot: the run's
scores land as they come, so the page sees them grow until the run is done.
Each score is read from the eval's own result, as the explanation's series
reads the eval (``output_bool`` for a pass/fail eval, ``output_float`` for a
score), not from the run's answer labels, which hold a choice. Two reads,
bounded by the re-score's sample (``rescore.SAMPLE_PER_WINDOW`` rows a side,
one result a row from each version).

- ``scores``: each side's mean under each version, over the rows both
  versions answered, so the two read the same rows.
- ``days``: the same per UTC day of the rows, the two "rulers" the page
  draws over the explanation's days.
- ``split``: the reported change (the new version after the onset against
  the old one before it) in two parts that add up to it on the sample: the
  eval's own part, the new version against the old on the rows after the
  onset, and the rows' part, the old version after against before.
- ``flips``: for a pass/fail eval, how many of the rows both versions
  answered pass under the old version and fail under the new (``worse``),
  the other way (``better``) or got the same verdict (``same``); None for a
  score, which has no verdict to flip.
- ``odds``: how sure the flips are, by the sign test: ``p``, the chance that
  the rows that flipped would split this unevenly between worse and better
  by chance alone (two-sided, exact), its ``bucket`` in the page's words, and
  ``range``, the 95% range of the share of rows that got worse, in points.
  None without flips.
- ``example``: for a pass/fail eval over traces, one trace the old version
  passed and the new one failed (``{trace_id, side}``), the page's single
  example scored both ways; None otherwise.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from django.db import connection
from django.utils import timezone

from tracer.models.eval_task import EvalTaskStatus
from tracer.models.instant_eval import InstantEvalRow
from tracer.models.why import COMPLETED, FAILED, RUNNING, WhyRescore
from tracer.services.why import explain, lanes, rescore

PASS_FAIL = "PASS_FAIL"
SCORE = "SCORE"
UNNAMED = "Eval"

# Each of the run's settled results for the two pinned copies, the newest
# per row and copy, with the row id its unit names (as the run's rows do).
# Errors, skips and results still running carry no score.
_SCORES = """
SELECT DISTINCT ON (row_id, config_id) row_id, config_id, output_bool, output_float
FROM (
  SELECT CASE l.target_type
           WHEN 'session' THEN l.trace_session_id::text
           WHEN 'trace' THEN l.trace_id::text
           ELSE l.observation_span_id::text END AS row_id,
         l.custom_eval_config_id AS config_id,
         l.output_bool, l.output_float, l.updated_at
  FROM tracer_eval_logger l
  WHERE l.eval_task_id = %(task)s
    AND l.custom_eval_config_id = ANY(%(configs)s::uuid[])
    AND l.deleted = false
    AND l.error = false
    AND COALESCE(l.skipped_reason, '') = ''
    AND l.status NOT IN ('pending', 'running')
) s
ORDER BY row_id, config_id, updated_at DESC
"""


def value_of(output_bool, output_float, output) -> float | None:
    """A result as the explanation's series reads the eval: 100 for a pass
    and 0 for a fail, or a score in percent (a score of 0.8 is 80). None for
    a result with no value of that kind."""
    if output == PASS_FAIL:
        if output_bool is None:
            return None
        return 100.0 if output_bool else 0.0
    if output_float is None:
        return None
    found = float(output_float)
    return found * 100 if math.isfinite(found) else None


def _scores(rescore_row: WhyRescore, output) -> list[tuple[str, str, float]]:
    """``(row id, config id, value)`` for each settled result of the run's
    two copies."""
    configs = [str(rescore_row.old_config_id), str(rescore_row.new_config_id)]
    with connection.cursor() as cur:
        cur.execute(
            _SCORES, {"task": str(rescore_row.eval_task_id), "configs": configs}
        )
        rows = cur.fetchall()
    found = []
    for row_id, config_id, output_bool, output_float in rows:
        value = value_of(output_bool, output_float, output)
        if value is not None:
            found.append((str(row_id), str(config_id), value))
    return found


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _flips(both: list[dict], output, unit) -> dict | None:
    """The rows both versions answered, by how their verdict moved: worse
    when only the new version fails one, better when only the old one does.
    None for a score or with no such rows."""
    if output != PASS_FAIL or not both:
        return None
    worse = sum(1 for e in both if e[rescore.OLD] > e[rescore.NEW])
    better = sum(1 for e in both if e[rescore.OLD] < e[rescore.NEW])
    rows = unit if unit in ("sessions", "traces", "spans") else "rows"
    return {
        "worse": worse,
        "better": better,
        "same": len(both) - worse - better,
        "matched_on": f"the same {rows}, scored by both versions",
    }


def _example(both: list[dict], output, unit) -> dict | None:
    """``{trace_id, side}``: one trace the old version passed and the new one
    failed, the page's single example scored both ways. A trace after the
    change first, since that is the drop the page explains, then one before
    it; the lowest id of those, so the same scores give the same example.
    None for a score, which has no verdict, for rows that are not traces (a
    session has no one trace to open), or with no such trace."""
    if output != PASS_FAIL or unit != "traces":
        return None
    flipped = [e for e in both if e[rescore.OLD] > e[rescore.NEW]]
    if not flipped:
        return None
    pick = min(flipped, key=lambda e: (e["side"] != rescore.AFTER, e["row_id"]))
    return {"trace_id": pick["row_id"], "side": pick["side"]}


def sign_odds(flips: dict | None) -> dict | None:
    """The sign test on ``flips`` (see the module): ``{p, bucket, range}``, or
    None without rows. With no row flipped either way, nothing is uneven and
    ``p`` is 1."""
    if not flips:
        return None
    worse, better = flips["worse"], flips["better"]
    n = worse + better + flips["same"]
    if not n:
        return None
    flipped = worse + better
    tail = sum(math.comb(flipped, k) for k in range(max(worse, better), flipped + 1))
    p = min(1.0, 2 * tail / 2**flipped) if flipped else 1.0
    share = worse / n
    return {
        "p": p,
        "bucket": explain.odds(p),
        "range": 1.96 * math.sqrt(share * (1 - share) / n) * 100,
    }


def _version(rescore_row: WhyRescore, version) -> dict:
    config = rescore_row.custom_eval_config
    template = getattr(config, "eval_template", None)
    name = getattr(config, "name", "") or getattr(template, "name", "") or UNNAMED
    number = getattr(version, "version_number", None)
    return {
        "label": f"{name} v{number}" if number else name,
        "version": number,
    }


# A run's states that end it without a finished score.
STOPPED = (EvalTaskStatus.FAILED, EvalTaskStatus.DELETED, EvalTaskStatus.PAUSED)
# A re-score still running this long after it started is read as failed, so
# the page stops waiting on it.
GIVE_UP_AFTER = timedelta(hours=6)
STOPPED_ERROR = "The re-score's run stopped before it finished."
LATE_ERROR = "The re-score didn't finish."
UNANSWERED_ERROR = "The re-score finished without scoring any rows."


def _status(rescore_row: WhyRescore, answered: int, expected: int) -> tuple:
    """``(status, error)``: failed when the re-score failed, its run stopped
    unfinished (failed, paused or deleted), it finished with no row answered
    by both versions or it has run longer than ``GIVE_UP_AFTER``; completed
    once its run is done or every row is answered by both versions; running
    otherwise."""
    task = rescore_row.eval_task
    if rescore_row.status == FAILED:
        return FAILED, rescore_row.error or STOPPED_ERROR
    done = task is not None and task.status == EvalTaskStatus.COMPLETED
    if rescore_row.status == COMPLETED or done or (expected and answered >= expected):
        if not answered:
            return FAILED, UNANSWERED_ERROR
        return COMPLETED, ""
    if task is None or task.deleted or task.status in STOPPED:
        return FAILED, STOPPED_ERROR
    started = rescore_row.created_at
    if started is not None and timezone.now() - started > GIVE_UP_AFTER:
        return FAILED, LATE_ERROR
    return RUNNING, ""


def read(rescore_row: WhyRescore, output) -> dict:
    """The re-score's state and what it found so far (see the module)."""
    windows = rescore_row.windows or {}
    side_of: dict[str, str] = {}
    rows = {}
    # A side's name; a scored row's side is None when it is in neither window.
    side: str | None
    for side in rescore.SIDES:
        ids = [str(i) for i in (windows.get(side) or {}).get("row_ids") or []]
        rows[side] = len(ids)
        side_of.update(dict.fromkeys(ids, side))
    copies = {
        str(rescore_row.old_config_id): rescore.OLD,
        str(rescore_row.new_config_id): rescore.NEW,
    }
    found: dict[str, dict] = {}
    if rescore_row.eval_task_id and rescore_row.old_config_id:
        rows_read = InstantEvalRow.objects.filter(task_id=rescore_row.eval_task_id)
        times = dict(rows_read.values_list("row_id", "time"))
        for row_id, config_id, value in _scores(rescore_row, output):
            copy = copies.get(config_id)
            side = side_of.get(row_id)
            if copy is None or side is None:
                continue
            entry = found.setdefault(
                row_id, {"side": side, "at": times.get(row_id), "row_id": row_id}
            )
            entry[copy] = value
    both = [e for e in found.values() if rescore.OLD in e and rescore.NEW in e]
    expected = sum(rows.values())
    scores: dict[str, dict] = {}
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
    status, error = _status(rescore_row, len(both), expected)
    flips = _flips(both, output, rescore_row.unit)
    return {
        "id": str(rescore_row.id),
        "status": status,
        "error": error,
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
        "flips": flips,
        "odds": sign_odds(flips),
        "example": _example(both, output, rescore_row.unit),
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


def allowed(state: dict | None) -> bool:
    """Whether a new re-score may start, given ``latest``'s state: there is
    none yet, or the newest failed (a stopped or late run that still answered
    every row reads completed)."""
    return state is None or bool(state["status"] == FAILED)
