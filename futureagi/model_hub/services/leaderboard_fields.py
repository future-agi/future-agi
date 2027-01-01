"""Runs catalogue field adapters using only scoped, public persisted evidence."""

import re
from statistics import median

from django.db.models import Q

from accounts.models.user import User
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.experiments import ExperimentRunItem
from model_hub.serializers.dataset_versions import dataset_version_order
from model_hub.services.results_catalog import bounded_list, known_number, live_runs
from model_hub.services.run_metadata_public import (
    RUN_WRITE_METADATA_KEY,
    public_run_metadata,
)

SYSTEM = [
    {"key": "ops:cost", "name": "Cost", "unit": "USD"},
    {"key": "ops:latency", "name": "Latency", "unit": "ms"},
    {"key": "ops:tokens", "name": "Tokens", "unit": "tokens"},
]


def enrich_dataset_version_numbers(dataset, runs):
    """Add each run's immutable dataset version number in one bulk query."""
    numbers = {
        str(pk): number
        for pk, number in DatasetVersion.all_objects.filter(
            dataset=dataset,
            id__in={r["dataset_version_id"] for r in runs if "dataset_version_id" in r},
        )
        .annotate(number=dataset_version_order()["number"])
        .values_list("id", "number")
    }
    for run in runs:
        if run.get("dataset_version_id") in numbers:
            run["dataset_version"] = {
                **(run.get("dataset_version") or {}),
                "number": numbers[run["dataset_version_id"]],
            }


def enrich(dataset, runs):
    ids = [r["run_id"] for r in runs]
    stored = bounded_list(
        live_runs(dataset).filter(id__in=ids).select_related(None).only("metadata"),
        ("metadata",),
    )
    metadata = {str(r.id): public_run_metadata(r.metadata) for r in stored}
    authors = {}
    for record in stored:
        internal = (record.metadata or {}).get(RUN_WRITE_METADATA_KEY)
        creation = internal.get("creation") if isinstance(internal, dict) else None
        if isinstance(creation, dict):
            authors[str(record.id)] = creation.get("created_by_id")
    names = {
        str(u.id): u.name
        for u in User.objects.filter(id__in=[v for v in authors.values() if v])
    }
    items = bounded_list(
        ExperimentRunItem.no_workspace_objects.filter(
            Q(error__isnull=True) | Q(error=None),
            run_id__in=list(metadata),
            deleted=False,
            status="completed",
        ).only("run_id", "cost", "latency_ms", "token_usage"),
        ("token_usage",),
    )
    groups = {}
    for item in items:
        usage = item.token_usage if isinstance(item.token_usage, dict) else {}
        total = known_number(usage.get("total_tokens"))
        if total is None:
            parts = [
                known_number(usage.get(k))
                for k in ("prompt_tokens", "completion_tokens")
            ]
            total = sum(parts) if all(v is not None for v in parts) else None
        for key, value in (
            ("ops:cost", item.cost),
            ("ops:latency", item.latency_ms),
            ("ops:tokens", total),
        ):
            if known_number(value) is not None:
                groups.setdefault((str(item.run_id), key), []).append(value)
    # The number the dataset's version list shows; the run list sends only the id.
    enrich_dataset_version_numbers(dataset, runs)
    for run in runs:
        run["metadata"] = metadata.get(run["run_id"], run.get("metadata", {}))
        run["dataset_metadata"] = dataset.metadata
        if run["run_id"] in authors:
            run["created_by"] = names.get(authors[run["run_id"]])
        for definition in SYSTEM:
            key = definition["key"]
            values = groups.get((run["run_id"], key))
            if values:
                run.setdefault("metrics", {}).setdefault("aggregates", {})[key] = {
                    "avg": sum(values) / len(values),
                    "n": len(values),
                    "p50": median(values),
                }


def metric(run, key):
    metrics = run.get("metrics") or {}
    aggregate = metrics.get("aggregates", {}).get(key, metrics.get(key, {}))
    aggregate = aggregate if isinstance(aggregate, dict) else {}
    value = known_number(aggregate.get("avg", aggregate.get("value")))
    return value, aggregate.get("n")


def config_key(run):
    if run.get("config_key"):
        return run["config_key"]
    c, target = run.get("config") or {}, run.get("target") or {}
    source = run.get("source")
    source = source if isinstance(source, dict) else {"kind": source}
    kinds = {"prompt", "agent", "code", "harness", "voice", "http", "traces", "upload"}
    kind = next(
        (v for v in (c.get("kind"), source.get("kind"), run.get("kind")) if v in kinds),
        None,
    )
    if kind is None:
        kind = (
            "agent"
            if run.get("task_kind") == "graph"
            or (run.get("target_type") == "agent" or target.get("graph_id"))
            else "http"
            if run.get("target_type") == "http"
            else "upload"
            if (
                run.get("target_type") == "external"
                or run.get("task_kind") == "external"
            )
            else "prompt"
        )
    identity = next(
        (
            v
            for v in (
                (c.get("prompt") or {}).get("id"),
                (c.get("agent") or {}).get("graph_id"),
                (c.get("harness") or {}).get("name"),
                (c.get("code") or {}).get("repo"),
                (c.get("traces") or {}).get("project_id"),
                target.get("prompt_id"),
                target.get("graph_id"),
                run.get("name"),
                "",
            )
            if v is not None
        ),
        "",
    )
    model = (c.get("model") or {}).get("id")
    if model is None:
        model = (c.get("harness") or {}).get("model", target.get("model", ""))
    return "|".join(str(v) for v in (kind, identity, model))


def filter_fields(run, definitions):
    fields = {
        key: run.get(key)
        for key in (
            "label",
            "name",
            "status",
            "created_at",
            "created_by",
            "tags",
            "dataset",
        )
    }
    target, config = run.get("target") or {}, run.get("config") or {}
    creator = fields["created_by"] or (run.get("metadata") or {}).get("created_by")
    fields["status"] = run.get("filter_status", fields["status"])
    fields["created_by"] = (
        creator.get("name", creator.get("id")) if isinstance(creator, dict) else creator
    )
    created = fields["created_at"]
    if hasattr(created, "isoformat"):
        fields["created_at"] = created.isoformat().replace("+00:00", "Z")
    # A stored run says "graph" for an agent and "external" for an endpoint.
    kind = run.get("task_kind", run.get("kind"))
    kind = "http" if run.get("source") == "http" else {"graph": "agent"}.get(kind, kind)
    fields.update(
        experiment=run.get("experiment_name"),
        kind=run.get("target_type", kind),
        model=target.get("model", target.get("model_name", run.get("model"))),
        dataset_version=(run.get("dataset_version") or {}).get("number"),
        is_baseline=bool(run.get("is_dataset_baseline")),
        config_key=config_key(run),
        cost_usd=metric(run, "ops:cost")[0],
        latency_p50=known_number(
            ((run.get("metrics") or {}).get("aggregates") or {})
            .get("ops:latency", {})
            .get("p50")
        ),
    )
    if fields["model"] is None:
        fields["model"] = (config.get("model") or {}).get("name")
    if fields["latency_p50"] is None:
        seconds = known_number((run.get("metrics") or {}).get("latency_p50_s"))
        fields["latency_p50"] = seconds * 1000 if seconds is not None else None
    for root in ("metadata", "dataset_metadata"):
        fields[root] = run.get(root) or {}
        if isinstance(fields[root], dict):
            fields.update({f"{root}.{k}": v for k, v in fields[root].items()})
    for key, definition in definitions.items():
        name = re.sub(r"[^a-z0-9]+", "_", definition.get("name", key).lower())
        name = name.strip("_")
        value, n = metric(run, key)
        fields.setdefault(name, value)
        fields.setdefault(f"{name}.n", n)
    return {key.lower(): value for key, value in fields.items()}
