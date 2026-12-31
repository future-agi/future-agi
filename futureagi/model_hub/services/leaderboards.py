"""Rank current assessed run values, following every source continuation."""

import hashlib
import json
import re
from collections import Counter

from django.core.serializers.json import DjangoJSONEncoder

from model_hub.models.experiments import ExperimentsTable
from model_hub.models.workspace_tags import ExperimentTag
from model_hub.services.leaderboard_fields import SYSTEM, enrich, filter_fields, metric
from model_hub.services.leaderboard_filter import compile_filter
from model_hub.services.results_catalog import (
    ResultsReadError,
    known_number,
    list_results_runs,
)
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_dataset_queryset,
)


class BoardInvalid(ValueError):
    def __init__(self, field, message):
        self.errors = {field: message}
        super().__init__(message)


def tell_apart(definitions, carriers, runs):
    """Say where evaluators of one name ran (``ran_in``); others stay as they are.

    Every experiment keeps evaluators of its own, so several of one name are
    normal on a board. The experiment's name tells them apart, then the
    dataset's where the runs come from several (each has experiment names and
    run numbers of its own), then the run number. The editor names its options
    by the same rule (leaderboardModel.js, tellApart).
    """
    by_id = {run["run_id"]: run for run in runs}
    evals = {k: d for k, d in definitions.items() if d["kind"] == "eval"}
    for field in ("experiment_name", "dataset", "label"):
        if field == "dataset" and len({run.get(field) for run in runs}) < 2:
            continue
        titles = {
            key: (
                re.sub(r"[\W_]+", " ", d.get("name") or "").strip().casefold(),
                d.get("ran_in"),
            )
            for key, d in evals.items()
        }
        counts = Counter(titles.values())
        for key, definition in evals.items():
            if counts[titles[key]] < 2:
                continue
            names = [by_id.get(i, {}).get(field) for i in carriers[key]]
            names = list(dict.fromkeys(name for name in names if name))
            if not names:
                continue
            more = f" and {len(names) - 1} more" if len(names) > 1 else ""
            before = f"{definition['ran_in']}, " if definition.get("ran_in") else ""
            definition["ran_in"] = f"{before}{names[0]}{more}"


def read_sources(request, ids, *, allow_missing=False):
    ids = list(dict.fromkeys(str(value) for value in ids))
    datasets = {
        str(d.id): d for d in scoped_dataset_queryset(request).filter(pk__in=ids)
    }
    if not allow_missing and set(ids) != set(datasets):
        raise ResultsReadError("Dataset not found", 404)
    runs = []
    definitions = {
        d["key"]: {**d, "kind": "system", "label": d["name"], "higher_is_better": False}
        for d in SYSTEM
    }
    carriers: dict[str, list[str]] = {}
    for dataset_id in ids:
        if dataset_id not in datasets:
            continue
        offset, total = 0, None
        seen = set()
        while True:
            page = list_results_runs(
                request,
                dataset_id,
                {
                    "include": ["metrics", "config"],
                    "limit": 500,
                    "offset": offset,
                },
            )
            total = page["count"] if total is None else total
            if total != page["count"]:
                raise ResultsReadError("Runs changed while loading; retry", 409)
            for definition in page["metric_defs"]:
                key = definition["key"]
                carriers.setdefault(key, []).extend(definition.get("runs") or [])
                definitions.setdefault(
                    key,
                    {
                        **definition,
                        "kind": definition.get("kind", "eval"),
                        "label": definition.get("name", key),
                    },
                )
            enrich(datasets[dataset_id], page["results"])
            for run in page["results"]:
                if run["run_id"] in seen:
                    raise ResultsReadError("Runs changed while loading; retry", 409)
                seen.add(run["run_id"])
                runs.append(
                    {
                        **run,
                        "dataset_id": dataset_id,
                        "dataset": datasets[dataset_id].name,
                        "is_dataset_baseline": run["run_id"]
                        == page.get("baseline_run_id"),
                    }
                )
            if len(runs) > 10000:
                raise ResultsReadError("Leaderboard exceeds 10000 runs", 409)
            if not page["has_more"]:
                if len(seen) != total:
                    raise ResultsReadError("Incomplete run catalog; retry", 409)
                break
            if not page["results"] or page["next"] != offset + len(page["results"]):
                raise ResultsReadError("Run catalog did not advance", 409)
            offset = page["next"]
    tell_apart(definitions, carriers, runs)
    tags = {}
    for experiment_id, name in (
        ExperimentTag.objects.filter(
            experiment_id__in=[
                r["experiment_id"] for r in runs if r.get("experiment_id")
            ],
            tag__organization=request_organization(request),
            tag__workspace=request_workspace(request),
        )
        .order_by("created_at", "id")
        .values_list("experiment_id", "tag__name")
    ):
        tags.setdefault(str(experiment_id), []).append(name)
    for run in runs:
        run["filter_status"] = status_of(run)
        run["tags"] = tags.get(str(run.get("experiment_id")), [])
    return (
        [{"id": key, "name": datasets[key].name} for key in ids if key in datasets],
        runs,
        definitions,
    )


def source_names(request, ids):
    """The board's readable sources, without reading runs."""
    ids = list(dict.fromkeys(str(value) for value in ids))
    names = {
        str(pk): name
        for pk, name in scoped_dataset_queryset(request)
        .filter(pk__in=ids)
        .values_list("id", "name")
    }
    return [{"id": key, "name": names[key]} for key in ids if key in names]


def visible_definition(definition, datasets):
    """The definition as the caller may see it, and how many sources it hides.

    A source the caller cannot read (deleted, moved, or not shared with them)
    is counted, never named: its id is not the caller's to learn.
    """
    readable = {d["id"] for d in datasets}
    shown = [i for i in definition["dataset_ids"] if i in readable]
    return (
        {**definition, "dataset_ids": shown},
        len(definition["dataset_ids"]) - len(shown),
    )


def has_unshared_sources(request, ids):
    """Whether a source still in this workspace is not shared with the caller.

    The workspace dataset scope (``scoped_dataset_queryset``) has no
    per-dataset access lists yet: every dataset still in the caller's
    workspace is readable by every member, so no source is unshared. A
    source that is deleted or moved out of the workspace is not "unshared";
    ``visible_definition`` counts it as unavailable instead.
    """
    return False


def status_of(run):
    status = {
        "completed": "Completed",
        "partial": "PartialCompleted",
        "running": "Running",
        "failed": "Failed",
        "draft": "Draft",
        "queued": "Queued",
        "cancelled": "Cancelled",
    }.get(run.get("status"), run.get("status"))
    progress = run.get("progress") or {}
    ledger = (run.get("ledger") or {}).get("rows") or {}
    errors = known_number(progress.get("errors"))
    if errors is None:
        errors = sum(
            known_number(v) or 0 for v in (ledger.get("errored") or {}).values()
        )
    played = (
        progress.get("done")
        or progress.get("total")
        or ledger.get("total")
        or run.get("examples")
        or 0
    )
    if status in {"Completed", "PartialCompleted"} and errors > 0:
        return "Failed" if played > 0 and errors >= played else "PartialCompleted"
    return status


def prepare(
    data,
    sources,
    *,
    preserve_dataset_ids=False,
    allow_missing_columns=False,
):
    datasets, runs, definitions = sources
    if not preserve_dataset_ids:
        data = {**data, "dataset_ids": [d["id"] for d in datasets]}
    missing = [c["key"] for c in data["columns"] if c["key"] not in definitions]
    if missing and not allow_missing_columns:
        raise BoardInvalid("columns", f"These datasets have no {', '.join(missing)}.")
    if missing and allow_missing_columns:
        # Keep an unavailable metric column renderable while its source is
        # deleted or temporarily unreadable.  The placeholder is deliberately
        # non-scoring; it lets PATCH rename/remove the source without a 500
        # from the default sort and lets the read path report no value.
        for key in missing:
            definitions.setdefault(
                key,
                {
                    "key": key,
                    "name": key,
                    "label": key,
                    "kind": "eval",
                    "higher_is_better": False,
                },
            )
    column = data["columns"][0]["key"]
    sort = data.get("sort") or {
        "column": column,
        "dir": "asc"
        if definitions[column].get("higher_is_better") is False
        else "desc",
    }
    if sort["column"] not in [c["key"] for c in data["columns"]]:
        raise BoardInvalid("sort", "Sort by one of the columns.")
    try:
        compile_filter(data["run_filter"], filter_fields({}, definitions))
    except ValueError as exc:
        raise BoardInvalid("run_filter", str(exc)) from exc
    return {**data, "sort": sort}


def definition_of(board):
    return {
        **board.definition,
        "id": str(board.id),
        "created_by": board.created_by,
        "created_at": board.created_at,
        "updated_at": board.updated_at,
    }


def page_info(count, query):
    limit, offset = query.get("limit", 100), query.get("offset", 0)
    return {
        "count": count,
        "limit": limit,
        "offset": offset,
        "next": offset + limit if offset + limit < count else None,
    }


def _leaderboard_run_name(run):
    raw = run.get("name")
    text = raw.strip() if isinstance(raw, str) else ""
    label = run.get("label")
    recorded = run.get("recorded_target")
    if not isinstance(recorded, dict):
        return raw
    target_type = recorded.get("target_type")
    target = recorded.get("target")
    if not isinstance(target, dict):
        return raw
    if target_type == "prompt":
        prompt_label = " ".join(
            part
            for part in (
                target.get("prompt_name"),
                target.get("prompt_version_name"),
            )
            if part
        )
        model = target.get("model") or ""
        if not prompt_label:
            return raw
        if (
            not text
            or text == label
            or (model and text.casefold() == str(model).strip().casefold())
        ):
            return f"{model} · {prompt_label}" if model else prompt_label
    elif target_type == "agent":
        agent_label = " ".join(
            part
            for part in (target.get("graph_name"), target.get("version_name"))
            if part
        )
        if agent_label and (not text or text == label):
            return agent_label
    return raw


def read_board(board, sources, query):
    datasets, runs, definitions = sources
    definition, unavailable = visible_definition(definition_of(board), datasets)
    # A board may retain a metric whose only source dataset was deleted. Keep
    # the column visible with an explicit unavailable definition so ranking
    # reads return unranked rows instead of indexing a missing key.
    for column in definition["columns"]:
        key = column["key"]
        definitions.setdefault(
            key,
            {
                "key": key,
                "name": key,
                "label": key,
                "kind": "eval",
                "higher_is_better": False,
            },
        )
    columns = [
        {
            **definitions[c["key"]],
            "label": c.get("label") or definitions[c["key"]]["label"],
        }
        for c in definition["columns"]
        if c["key"] in definitions
    ]
    error = None
    try:
        predicate = compile_filter(
            definition["run_filter"], filter_fields({}, definitions)
        )
        matched = [r for r in runs if predicate(filter_fields(r, definitions))]
    except ValueError as exc:
        matched, error = [], str(exc)
    rows, unranked = [], []
    left_out = {"no_value": 0, "not_finished": 0, "failed": 0, "stopped": 0}
    key = definition["sort"]["column"]
    for run in matched:
        run_status = status_of(run)
        if run_status not in {"Completed", "PartialCompleted"}:
            if run_status == "Failed":
                left_out["failed"] += 1
            elif run_status in {"Cancelled", "Stopped"}:
                left_out["stopped"] += 1
            else:
                left_out["not_finished"] += 1
            continue
        row = {
            field: run.get(field)
            for field in (
                "run_id",
                "label",
                "name",
                "experiment_id",
                "experiment_name",
                "dataset_id",
                "dataset",
                "tags",
                "status",
                "created_at",
            )
        }
        row["name"] = _leaderboard_run_name(run)
        row.update(rank=None, values={}, n={})
        for col in columns:
            row["values"][col["key"]], row["n"][col["key"]] = metric(run, col["key"])
        (rows if row["values"].get(key) is not None else unranked).append(row)

    def tie(row):
        label = tuple(
            (1, int(p)) if p.isdigit() else (0, p.casefold())
            for p in re.split(r"(\d+)", row["label"] or "")
        )
        return row["dataset"].casefold(), label, row["run_id"]

    rows.sort(key=tie)
    rows.sort(
        key=lambda r: r["values"][key], reverse=definition["sort"]["dir"] == "desc"
    )
    unranked.sort(key=tie)
    last_value = object()
    current_rank = 0
    for position, row in enumerate(rows, 1):
        value = row["values"][key]
        if value != last_value:
            current_rank = position
            last_value = value
        row["rank"] = current_rank
    left_out["no_value"] = len(unranked)
    snapshot = revision(
        [
            definition,
            datasets,
            columns,
            rows,
            unranked,
            left_out["not_finished"],
            left_out["failed"],
            left_out["stopped"],
            len(matched),
            error,
        ],
        query,
    )
    info = page_info(len(rows) + len(unranked), query)
    page = (rows + unranked)[info["offset"] : info["offset"] + info["limit"]]
    return {
        "definition": definition,
        "datasets": datasets,
        "columns": columns,
        "rows": [r for r in page if r["rank"] is not None],
        "unranked": [r for r in page if r["rank"] is None],
        "left_out": left_out,
        "matched": len(matched),
        "filter_error": error,
        **info,
        "unavailable_dataset_count": unavailable,
        "snapshot": snapshot,
        "empty_reason": empty_reason(datasets, runs, rows, unranked),
    }


EMPTY_REASONS = ("no_runs", "legacy_only", "filter_mismatch")


def empty_reason(datasets, runs, rows, unranked):
    """Why a board lists no run at all; None when it lists any.

    ``legacy_only``: the sources have experiments, but all of them predate
    tracked runs (no ExperimentRun), so nothing can be ranked until one is
    re-run. ``no_runs``: the sources have no runs and no experiments.
    ``filter_mismatch``: runs exist, but none is finished and matches the
    board's filter.
    """
    if rows or unranked:
        return None
    if runs:
        return "filter_mismatch"
    legacy = ExperimentsTable.no_workspace_objects.filter(
        dataset_id__in=[d["id"] for d in datasets],
        deleted=False,
        runs__isnull=True,
    ).exists()
    return "legacy_only" if legacy else "no_runs"


def revision(value, query):
    """Reject changed continuations instead of mixing two live rankings."""
    payload = json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True).encode()
    token = hashlib.sha256(payload).hexdigest()
    if query.get("snapshot") not in (None, token):
        raise ResultsReadError("Leaderboard changed while loading; retry", 409)
    return token
