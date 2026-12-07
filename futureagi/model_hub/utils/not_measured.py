"""Rows and evaluations an optimisation ran but could not grade.

An evaluation refused before anything was sent (its input too large to grade)
is not measured. It has no score, so it is never stored as a row or an
evaluation score, where it would read as a real 0. Instead:

- a row with every evaluation refused is noted in its trial's metadata under
  ``NOT_MEASURED_ROWS`` (row id -> what was refused), beside counts of the
  rows run and the rows measured;
- an evaluation refused on a graded row is kept in that row's own metadata.

A trial is stored again each time more of its rows arrive, so the note is
merged, never replaced: rows already noted stay, new ones are added, and a
row that has since been stored as graded leaves the note.
"""

from typing import Any

NOT_MEASURED_ROWS = "not_measured_rows"
ROWS_RUN = "rows_run"
ROWS_MEASURED = "rows_measured"


def _field(result: Any, name: str, default: Any = None) -> Any:
    if isinstance(result, dict):
        return result.get(name, default)
    return getattr(result, name, default)


def is_not_measured(result: Any) -> bool:
    """True only for a result explicitly marked as not measured."""
    return _field(result, "measured", True) is False


def refused_evaluations(result: Any) -> list[dict]:
    """What was refused for a result, as its evaluator listed it."""
    metadata = _field(result, "metadata") or {}
    return list(metadata.get("not_measured") or [])


def merge_not_measured_rows(
    metadata: dict,
    previous: dict | None,
    individual_results: dict | None,
    graded_row_ids: set[str],
) -> dict:
    """``metadata`` with the trial's not-measured note merged in.

    ``previous`` is the trial's stored metadata (or None for a new trial);
    ``graded_row_ids`` are the rows the trial now has stored items for.
    """
    noted = dict((previous or {}).get(NOT_MEASURED_ROWS) or {})
    for row_id, result in (individual_results or {}).items():
        if is_not_measured(result):
            noted[str(row_id)] = refused_evaluations(result)
    for row_id in graded_row_ids:
        noted.pop(str(row_id), None)

    merged = dict(metadata)
    if noted:
        merged[NOT_MEASURED_ROWS] = noted
    else:
        merged.pop(NOT_MEASURED_ROWS, None)
    merged[ROWS_MEASURED] = len(graded_row_ids)
    merged[ROWS_RUN] = len(graded_row_ids) + len(noted)
    return merged


def not_measured_listing(trial_metadata: dict | None, items: list[dict]) -> list[dict]:
    """Everything a trial ran but could not grade, for a row listing.

    ``items`` are the listed rows as ``{"id", "row_id", "metadata"}``. Each
    entry names the row (``id``, the listed row's id, only when the row is
    listed: a row with nothing graded is not), the evaluation and the reason.
    """
    entries = []
    for item in items:
        for refused in (item.get("metadata") or {}).get("not_measured") or []:
            entries.append(
                {"id": item["id"], "row_id": str(item["row_id"]), **_named(refused)}
            )
    noted = (trial_metadata or {}).get(NOT_MEASURED_ROWS) or {}
    for row_id, refusals in noted.items():
        for refused in refusals or [{}]:
            entries.append({"row_id": str(row_id), **_named(refused)})
    return entries


def _named(refused: dict) -> dict:
    return {
        "eval": refused.get("eval") or "unnamed eval",
        "reason": refused.get("reason") or "Not measured",
    }
