"""Best-of snapshots from the shared stored-score reader; no execution path."""

from decimal import ROUND_FLOOR, Decimal
from math import sqrt

from django.db.models import Q

from model_hub.models.best_of import DatasetBestOfResult
from model_hub.serializers.best_of import (
    BestOfResultSerializer,
    BestOfSummarySerializer,
)
from model_hub.services.results_catalog import (
    ResultsReadError,
    checked_runs,
    metric_definitions,
)
from model_hub.services.results_selection import _select_population


def population(dataset, run_ids, row_ids=None):
    filters = [] if row_ids is None else [{"type": "rows", "ids": row_ids}]
    return _select_population(
        dataset,
        run_ids,
        None,
        {"filters": filters},
        max_items=20000,
        per_run_limit=10000,
    )


def eval_options(selection):
    run_ids = {str(run.id) for run in selection.runs}
    return [
        {
            "key": metric["key"],
            "name": metric["name"],
            "output_type": metric["output_type"],
            "judge": False,
            "judge_model": None,
        }
        for metric in sorted(
            metric_definitions(selection.runs, comparison=True),
            key=lambda metric: metric["key"],
        )
        if set(metric["runs"]) == run_ids
        and metric["output_type"] in {"pass_fail", "score"}
    ]


def history(dataset, run_ids, example_id=None):
    # Match the drawer before limiting: unrelated new snapshots must never
    # hide an older result covering the opened example and visible runs.
    records = DatasetBestOfResult.objects.filter(
        dataset=dataset,
        summary__status="completed",
        summary__run_ids__contained_by=run_ids,
    )
    if example_id is not None:
        example_id = str(example_id)
        records = records.filter(
            Q(summary__row_ids=None)
            | Q(summary__row_ids__isnull=True)
            | Q(summary__row_ids__contains=[example_id]),
            payload__rows__contains=[{"example_id": example_id}],
        )
    records = records.only("id", "created_at", "summary").order_by(
        "-created_at", "-id"
    )[:50]
    summaries = []
    for record in records:
        try:
            checked_runs(dataset, record.summary["run_ids"])
        except ResultsReadError:
            continue
        summaries.append(
            BestOfSummarySerializer(
                {
                    **record.summary,
                    "id": record.id,
                    "created_at": record.created_at,
                }
            ).data
        )
    return summaries


def options(dataset, selection, example_id=None):
    return {
        "evals": eval_options(selection),
        "rows": len(selection.rows),
        "outputs": sum(
            cell["status"] == "completed"
            for row in selection.rows
            for cell in row["results"].values()
        ),
        "history": history(
            dataset,
            [str(run.id) for run in selection.runs],
            example_id,
        ),
    }


def decide_row(run_ids, scores, output_type):
    scored = sorted(run_id for run_id in run_ids if run_id in scores)
    if len(scored) < 2:
        return {"winner": None, "tied": [], "skipped": True}

    def granular(run_id):
        value = scores[run_id]
        if output_type == "pass_fail":
            return int(value >= 0.5)
        # Match Math.round(v * 1e6), including negative values, without overflow.
        return (Decimal(str(value)) * 1000000 + Decimal("0.5")).to_integral_value(
            rounding=ROUND_FLOOR
        )

    values = {run_id: granular(run_id) for run_id in scored}
    top = max(values.values())
    tied = [run_id for run_id in scored if values[run_id] == top]
    return {
        "winner": tied[0] if len(tied) == 1 else "tie",
        "tied": tied if len(tied) > 1 else [],
        "skipped": False,
    }


def interval(share, n):
    if not n:
        return {"low": 0.0, "high": 1.0}
    z = 1.96
    z2 = z * z
    denominator = 1 + z2 / n
    center = (share + z2 / (2 * n)) / denominator
    half = z / denominator * sqrt(share * (1 - share) / n + z2 / (4 * n * n))
    return {"low": max(0.0, center - half), "high": min(1.0, center + half)}


def create_result(dataset, selection, data):
    metric = next(
        (entry for entry in eval_options(selection) if entry["key"] == data["eval_id"]),
        None,
    )
    if metric is None:
        raise ResultsReadError("Pick an eval every picked run has.", 400)
    run_ids = data["run_ids"]
    rows = []
    for row in selection.rows:
        scores = {}
        for run_id in run_ids:
            cell = row["results"][run_id]
            score = cell["scores"].get(metric["key"], {})
            if cell["status"] == "completed" and score.get("value") is not None:
                scores[run_id] = score["value"]
        rows.append(
            {
                "example_id": row["example_id"],
                "row_order": row["row_order"] + 1,
                "order": sorted(run_ids),
                "scores": scores,
                **decide_row(run_ids, scores, metric["output_type"]),
            }
        )
    n = sum(not row["skipped"] for row in rows)
    shares = []
    for run_id in run_ids:
        wins = sum(row["winner"] == run_id for row in rows)
        share = wins / n if n else 0.0
        shares.append(
            {
                "run_id": run_id,
                "wins": wins,
                "ties": sum(run_id in row["tied"] for row in rows),
                "share": share,
                "ci": interval(share, n),
            }
        )
    summary = {
        "dataset_id": str(dataset.id),
        "run_ids": run_ids,
        "eval_key": metric["key"],
        "eval_name": metric["name"],
        "output_type": metric["output_type"],
        "mode": "max_score",
        "row_ids": data.get("row_ids"),
        "status": "completed",
        "judge_model": None,
        "judge_calls": 0,
        "judge_cost_usd": 0.0,
        "n": n,
        "skipped": len(rows) - n,
        "ties": sum(row["winner"] == "tie" for row in rows),
        "shares": shares,
    }
    return DatasetBestOfResult.objects.create(
        dataset=dataset,
        summary=summary,
        payload={**summary, "rows": rows},
    )


def read_result(dataset, result_id):
    record = DatasetBestOfResult.objects.filter(dataset=dataset, id=result_id).first()
    if record is None:
        raise ResultsReadError("Best-of result not found", 404)
    checked_runs(dataset, record.summary["run_ids"])
    return BestOfResultSerializer(
        {
            **record.payload,
            "id": record.id,
            "created_at": record.created_at,
        }
    ).data
