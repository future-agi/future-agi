"""Read-only, request-scoped FE catalog; never expose arbitrary config blobs."""

from collections import defaultdict
from math import ceil, isfinite
from typing import Any

from django.db.models import F, Func, JSONField, Q, Sum, TextField
from django.db.models.functions import Cast, Length
from rest_framework.exceptions import APIException

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.evals_metric import EvalTemplateVersion, UserEvalMetric
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.services.dataset_runs import (
    _counts_by_run,
    baseline_payload,
    get_baseline,
)
from model_hub.services.evaluator_comparison_identity import (
    comparison_keys,
    comparison_signature,
)
from model_hub.services.experiment_run_read import result_summaries
from model_hub.services.experiment_run_writes import (
    RunWriteError,
    _digest,
    _planned,
    dataset_version_comparison_key,
)
from model_hub.services.persisted_run_comparison import _bindings
from model_hub.services.recorded_evaluators import pins_definition
from model_hub.services.results_root_causes import pinned_metric_direction
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from tfc.middleware.workspace_context import workspace_scope_is_empty

MAX_ITEMS = 20000
MAX_BYTES = 16 * 1024 * 1024


INCOMPLETE_EVIDENCE_CODE = "incomplete_run_evidence"


class ResultsReadError(APIException):
    """Typed read failure; also preserves status through P04/DRF callers."""

    def __init__(self, message, status=409, *, error_code=None, run_ids=()):
        self.status = self.status_code = status
        self.error_code = error_code
        self.run_ids = tuple(str(run_id) for run_id in run_ids if run_id)
        super().__init__(message)


def scoped_dataset(request, dataset_id):
    dataset = scoped_dataset_queryset(request).filter(pk=dataset_id).first()
    if dataset is None:
        raise ResultsReadError("Dataset not found", 404)
    return dataset


def live_runs(dataset):
    return (
        ExperimentRun.no_workspace_objects.filter(
            Q(experiment__isnull=True)
            | Q(experiment__deleted=False, experiment__dataset_id=dataset.id),
            deleted=False,
            dataset_version__deleted=False,
            dataset_version__dataset_id=dataset.id,
            dataset_version__organization_id=dataset.organization_id,
            dataset_version__workspace_id=dataset.workspace_id,
        )
        .select_related("dataset_version", "experiment")
        .only(
            "id",
            "experiment_id",
            "dataset_version_id",
            "task_kind",
            "status",
            "ordinal",
            "experiment__id",
            "experiment__dataset_id",
            "experiment__deleted",
            "experiment__name",
            "experiment__description",
            "metadata",
            "model_config",
            "prompt_version_id",
            "agent_version_id",
            "evaluator_versions",
            "started_at",
            "completed_at",
            "created_at",
            "updated_at",
            "dataset_version__id",
            "dataset_version__dataset_id",
            "dataset_version__content_hash",
            # validate_evaluators checks these on every run; loaded here, they are
            # never looked up once per run.
            "deleted",
            "dataset_version__deleted",
            "dataset_version__organization_id",
            "dataset_version__workspace_id",
        )
    )


class _ScoresWithoutReasons(Func):
    """``score_refs`` without the evaluators' texts; a failed score keeps its own.

    A judge's text is many times the size of its score: read with every row it
    would fill the byte limit of a run that fits without it.
    """

    output_field = JSONField()
    template = (
        "(SELECT COALESCE(jsonb_agg("
        "CASE WHEN jsonb_typeof(ref) = 'object' AND ref ? 'explanation' "
        "AND ref ->> 'status' IS DISTINCT FROM 'error' "
        "THEN ref - 'explanation' ELSE ref END ORDER BY place), '[]'::jsonb) "
        "FROM jsonb_array_elements(CASE jsonb_typeof(%(expressions)s) "
        "WHEN 'array' THEN %(expressions)s ELSE '[]'::jsonb END) "
        "WITH ORDINALITY AS refs(ref, place))"
    )


class _MetadataWithoutReasons(Func):
    """An endpoint row's ``metadata`` without its evaluators' receipts.

    ``score_refs`` holds the same receipts; no results read uses this copy.
    """

    output_field = JSONField()
    template = (
        "(CASE jsonb_typeof(%(expressions)s) WHEN 'object' THEN %(expressions)s "
        "#- '{_futureagi_run_write,http,evaluations}' ELSE %(expressions)s END)"
    )


def bounded_list(queryset, fields, limit=MAX_ITEMS, *, reasons=False):
    """Check DB-side size before materializing JSON (UTF-8 <= four bytes/char).

    Evidence that fits only without the evaluators' texts is read without them,
    unless ``reasons``; results_grid.attach_reasons reads those of the rows on
    show. Taking them out costs time on every row, so a read that fits as it is
    stays as it is.
    """
    if queryset.count() > limit:
        raise ResultsReadError(
            "Selected evidence exceeds the read work limit; narrow the run set.", 503
        )

    def characters(value):
        return queryset.aggregate(n=Sum(Length(Cast(value, TextField()))))["n"] or 0

    sizes = {field: characters(field) for field in fields}
    slim: dict[str, Any] = {}
    if sum(sizes.values()) * 4 > MAX_BYTES and "score_refs" in sizes and not reasons:
        slim["score_refs"] = _ScoresWithoutReasons("score_refs")
        if "metadata" in sizes:
            slim["metadata"] = _MetadataWithoutReasons("metadata")
        sizes.update({field: characters(value) for field, value in slim.items()})
    if sum(sizes.values()) * 4 > MAX_BYTES:
        raise ResultsReadError(
            "Selected evidence exceeds the read byte limit; narrow the run set.", 503
        )
    if not slim:
        return list(queryset)
    rows = list(
        queryset.defer(*slim).annotate(
            **{f"slim_{field}": value for field, value in slim.items()}
        )
    )
    for row in rows:
        for field in slim:
            setattr(row, field, getattr(row, f"slim_{field}"))
    return rows


def checked_runs(dataset, ids):
    ids = [str(value) for value in ids]
    runs = bounded_list(
        live_runs(dataset).filter(id__in=ids),
        ("metadata", "model_config", "evaluator_versions"),
        limit=500,
    )
    by_id = {str(run.id): run for run in runs}
    if set(by_id) != set(ids):
        raise ResultsReadError("Run not found on this dataset", 404)
    validate_evaluators(dataset, runs)
    return [by_id[value] for value in ids]


def native_evaluator_metrics(dataset, run, pins):
    """Authorize this binding only; a snapshot is never a global metric scope."""
    from model_hub.models.native_experiment_runs import NativeRunBinding
    from model_hub.services.native_run_binding import (
        live_dataset,
        validate_run_references,
        validate_snapshot,
    )

    try:
        dataset = live_dataset(dataset)
        binding = (
            NativeRunBinding.objects.select_related(
                "snapshot__dataset_version",
                "snapshot__snapshot_dataset",
                "variant",
                "output_column",
                "run__experiment",
            )
            .filter(
                run_id=run.id,
                run__deleted=False,
                run__experiment__deleted=False,
                run__experiment__dataset=dataset,
            )
            .first()
        )
        if (
            binding is None
            or binding.snapshot.experiment_id != run.experiment_id
            # Bound HTTP versions are checked by validate_run_references below.
            or (
                run.task_kind != "external"
                and binding.snapshot.dataset_version_id != run.dataset_version_id
            )
            or binding.variant.deleted
            or binding.variant.experiment_id != run.experiment_id
            or binding.output_column.deleted
            or binding.output_column.dataset_id != binding.snapshot.snapshot_dataset_id
        ):
            raise RunWriteError("native binding is unavailable")
        validate_snapshot(binding.snapshot, dataset, binding.run.experiment)
        validate_run_references(binding, run, dataset, retired_ok=True)
        # Same rule as external runs: a historical pin may name a soft-deleted
        # evaluator (shown as retired); the scope and membership checks stay.
        metrics = {
            str(m.id): m
            for m in UserEvalMetric._base_manager.select_related("template").filter(
                Q(dataset_id=dataset.id)
                | Q(
                    dataset_id=binding.snapshot.snapshot_dataset_id,
                    source_id=str(run.experiment_id),
                ),
                id__in=pins,
            )
        }
        if set(metrics) != set(pins):
            raise RunWriteError("native evaluator membership is unavailable")
        return metrics
    except RunWriteError as exc:
        raise ResultsReadError("Native run provenance is unavailable", 404) from exc


def validate_evaluators(dataset, runs):
    if workspace_scope_is_empty():
        raise ResultsReadError("Evaluator not found on this dataset", 404)
    from model_hub.models.native_experiment_runs import NativeRunBinding

    bound_http_ids = set(
        NativeRunBinding.objects.filter(
            run_id__in=[run.id for run in runs],
            run__task_kind="external",
            snapshot__experiment__dataset=dataset,
        ).values_list("run_id", flat=True)
    )
    pairs, native_metrics, native_pins = [], {}, []
    for run in runs:
        if (
            run.deleted
            or run.dataset_version.deleted
            or run.dataset_version.dataset_id != dataset.id
            or run.dataset_version.organization_id != dataset.organization_id
            or run.dataset_version.workspace_id != dataset.workspace_id
        ):
            raise ResultsReadError("Run not found on this dataset", 404)
        try:
            pins = _bindings(run)
            comparison_keys(run)
        except RunWriteError as exc:
            raise ResultsReadError("Evaluator provenance is incomplete") from exc
        if run.experiment_id is not None and (
            run.task_kind != "external" or run.id in bound_http_ids
        ):
            native_metrics.update(native_evaluator_metrics(dataset, run, pins))
            native_pins.extend(
                (key, pin["evaluator_version_id"], pins_definition(pin))
                for key, pin in pins.items()
            )
        else:
            pairs.extend(pins.values())
    # A native pin is retired when its metric, template or pinned version was
    # soft-deleted, as for external pins below; its scope was checked above. A
    # pin on the evaluator's own definition (a built-in one) has no version row.
    saved_pins = {version for _, version, definition in native_pins if not definition}
    native_versions = (
        {
            str(v.id): v
            for v in EvalTemplateVersion._base_manager.filter(id__in=saved_pins)
        }
        if saved_pins
        else {}
    )
    native_retired = set()
    for key, version, definition in native_pins:
        pinned = native_versions.get(str(version))
        if (
            native_metrics[key].deleted
            or native_metrics[key].template.deleted
            or (not definition and (pinned is None or pinned.deleted))
        ):
            native_retired.add((key, version))
    metric_ids = {p["metric_id"] for p in pairs}
    # Historical pins may reference archived definitions. The base managers
    # avoid implicit soft-delete/workspace filters; explicit scope checks below
    # still apply, including legacy null scopes. Never resolve a replacement pin.
    metrics = {
        str(m.id): m
        for m in UserEvalMetric._base_manager.filter(
            id__in=metric_ids, dataset_id=dataset.id
        ).select_related("template")
    }
    versions = {
        str(v.id): v
        for v in EvalTemplateVersion._base_manager.filter(
            id__in={p["evaluator_version_id"] for p in pairs if not pins_definition(p)}
        )
    }
    retired_pairs = set(native_retired)
    for pair in pairs:
        m, v = (
            metrics.get(pair["metric_id"]),
            versions.get(pair["evaluator_version_id"]),
        )
        if (
            m is None
            or (v is None and not pins_definition(pair))
            or (v is not None and v.eval_template_id != m.template_id)
            or pair.get("template_id", str(m.template_id)) != str(m.template_id)
        ):
            raise ResultsReadError("Evaluator not found on this dataset", 404)
        template = m.template
        system = (
            template.owner == "system"
            and template.organization_id is None
            and template.workspace_id is None
        )
        if (
            m.organization_id not in (None, dataset.organization_id)
            or m.workspace_id not in (None, dataset.workspace_id)
            or (
                v is not None
                and (
                    v.organization_id not in (None, dataset.organization_id)
                    or v.workspace_id not in (None, dataset.workspace_id)
                )
            )
            or (
                not system
                and (
                    template.organization_id != dataset.organization_id
                    or template.workspace_id not in (None, dataset.workspace_id)
                )
            )
        ):
            raise ResultsReadError("Evaluator not found on this dataset", 404)
        if m.deleted or template.deleted or (v is not None and v.deleted):
            retired_pairs.add((pair["metric_id"], pair["evaluator_version_id"]))
    # Request-local display metadata only; no persisted state or execution grant.
    for run in runs:
        run._results_retired_evaluators = {
            key
            for key, pin in _bindings(run).items()
            if (key, pin["evaluator_version_id"]) in retired_pairs
        }
    return {**metrics, **native_metrics}


def pinned_baseline(dataset, requested=None):
    pin = get_baseline(dataset)
    pin_id = str(pin.run_id) if pin else None
    if pin_id:
        checked_runs(dataset, [pin_id])
    chosen = None if requested == "none" else requested or pin_id
    if chosen:
        checked_runs(dataset, [chosen])
    return str(chosen) if chosen else None, pin


def known_number(value):
    return value if type(value) in (int, float) and isfinite(value) else None


def settings_snapshot(value):
    if not isinstance(value, dict):
        return None
    result = {}
    for key in ("trials", "concurrency", "max_concurrency"):
        n = value.get(key)
        if type(n) is int and n > 0:
            result[key] = n
    if value.get("error_policy") in ("zero", "exclude"):
        result["error_policy"] = value["error_policy"]
    reducer = value.get("trial_reducer")
    kinds = {"mean", "median", "mode", "max", "pass_at_k", "pass_hat_k", "at_least"}
    if isinstance(reducer, dict) and reducer.get("kind") in kinds:
        if reducer["kind"] != "at_least":
            result["trial_reducer"] = {"kind": reducer["kind"]}
        elif type(reducer.get("n")) is int and reducer["n"] > 0:
            result["trial_reducer"] = {"kind": "at_least", "n": reducer["n"]}
    elif reducer is None and "trial_reducer" in value:
        result["trial_reducer"] = None
    for key in ("limits", "row_limits"):
        if isinstance(value.get(key), dict):
            result[key] = {
                k: v
                for k, v in value[key].items()
                if k in {"tokens", "messages", "cost_usd", "timeout_s", "max_cost_usd"}
                and known_number(v) is not None
                and v >= 0
            }
    return result or None


def safe_config(run):
    """Allowlist public scalar settings; never pass through provider/tool config."""
    raw = run.model_config if isinstance(run.model_config, dict) else {}
    model = raw.get("model")
    public = {}
    if isinstance(model, str):
        public["model"] = {"name": model[:200]}
    elif isinstance(model, dict):
        public["model"] = {
            k: model[k][:200]
            for k in ("name", "provider")
            if isinstance(model.get(k), str)
        }
    for k in ("temperature", "top_p", "max_tokens"):
        if known_number(raw.get(k)) is not None:
            public[k] = raw[k]
    if run.agent_version_id:
        public["agent"] = {"version_id": str(run.agent_version_id)}
    if run.prompt_version_id:
        public["prompt_version_id"] = str(run.prompt_version_id)
    return public or None


def metric_shape(pin):
    """Project only typed display metadata from the immutable evaluator pin."""
    config = pin.get("config_snapshot")
    external = config.get("external") if isinstance(config, dict) else None
    external = external if isinstance(external, dict) else {}
    raw = external.get("output_type") or pin.get("output_type_normalized")
    output_type = {
        "boolean": "pass_fail",
        "bool": "pass_fail",
        "binary": "pass_fail",
        "pass_fail": "pass_fail",
        "percentage": "score",
        "numeric": "score",
        "score": "score",
        "choice": "choice",
    }.get(raw)
    # A deterministic eval with a choice map is a choice eval: its cells read
    # the chosen label. Without a map it stays untyped, as before.
    choices = pin.get("choice_scores")
    if raw in ("deterministic", "choices") and isinstance(choices, dict) and choices:
        output_type = "choice"
    # The one direction rule of the grid, matrix and analysis (WD-REST3).
    higher = pinned_metric_direction(pin)
    return {"kind": "eval", "output_type": output_type, "higher_is_better": higher}


def pinned_choice_scores(pin, metric=None):
    """The {label: score} map a choice pin scored with, for labels only, or None.

    The pin's own map; the binding's map only gives a score to a choice that
    has none, as the evaluator applies them. A native pin keeps only a digest
    of its binding config, so the live binding counts only while it is the one
    that ran; a pin with no binding record proves no map. A multi-choice score
    is the mean of the picked labels, so it never names one label. A label
    never gives a verdict or a direction.
    """
    from evaluations.engine.instance import choice_score_override

    snapshot = pin.get("config_snapshot")
    if snapshot is None and pin.get("explicit_pin"):
        # A native pin names the version it ran and leaves its settings there.
        version = getattr(metric, "pinned_version", None)
        if version is not None and str(version.pk) == pin["evaluator_version_id"]:
            snapshot = version.config_snapshot
    scores = pin.get("choice_scores")
    if isinstance(snapshot, dict):
        # As the evaluator reads a version: its own scores come first.
        scores = scores or snapshot.get("choice_scores")
    if not isinstance(scores, dict) or not scores or "binding_config" not in pin:
        return None
    if (isinstance(snapshot, dict) and snapshot.get("multi_choice")) or getattr(
        getattr(metric, "template", None), "multi_choice", False
    ):
        return None
    binding = pin["binding_config"]
    if isinstance(binding, dict) and set(binding) == {"sha256"}:
        config = getattr(metric, "config", None)
        try:
            if metric is None or _digest(config) != binding["sha256"]:
                return None
        except RunWriteError:
            return None
    else:
        config = binding
    choices = snapshot.get("choices") if isinstance(snapshot, dict) else None
    unscored = {c for c in choices or [] if isinstance(c, str)} - {*scores}
    saved = choice_score_override(config) or {}
    merged = {**scores, **{k: v for k, v in saved.items() if k in unscored}}
    settings = config if isinstance(config, dict) else {}
    run_config = settings.get("run_config")
    if not isinstance(run_config, dict):
        run_config = {}
    own_map = run_config.get("choice_scores")
    if isinstance(own_map, dict) and own_map:
        from evaluations.decision_models import is_decision_model

        template = getattr(metric, "template", None)
        if is_decision_model(
            run_config.get("model")
            or settings.get("model")
            or getattr(metric, "model", None)
            or (getattr(template, "config", None) or {}).get("model")
        ):
            # A decision model scores with the map of its run settings.
            merged = own_map
    if len(merged) > 100 or any(
        not isinstance(label, str)
        or not label.strip()
        or len(label) > 200
        or known_number(value) is None
        for label, value in merged.items()
    ):
        return None
    return merged


def metric_definitions(runs, metrics=None, *, comparison=False):
    # Local keys match row Runs; comparison readers explicitly opt into aliases.
    # `metrics`: what validate_evaluators already returned for these runs, so
    # a caller that validated them does not validate them again.
    if metrics is None:
        metrics = (
            validate_evaluators(runs[0].dataset_version.dataset, runs) if runs else {}
        )
    # Current availability is scoped separately from immutable run identities.
    # Never resolve a historical version label through today's default or row.
    from django.db.models import OuterRef, Subquery

    from model_hub.services.eval_version_definition import (
        DEFINITION_FIELDS,
        version_label,
    )
    from model_hub.services.results_feedback import feedback_targets

    latest_versions = {}
    if runs:
        dataset = runs[0].dataset_version.dataset
        workspace_ids = {dataset.workspace_id} | {
            metric.workspace_id for metric in metrics.values()
        }
        visible = EvalTemplateVersion._base_manager.filter(
            Q(organization_id=dataset.organization_id) | Q(organization__isnull=True),
            Q(workspace_id__in=workspace_ids) | Q(workspace__isnull=True),
            (
                Q(
                    eval_template__owner="user",
                    eval_template__organization_id=dataset.organization_id,
                )
                & (
                    Q(eval_template__workspace_id__in=workspace_ids)
                    | Q(eval_template__workspace__isnull=True)
                )
            )
            | Q(
                eval_template__owner="system",
                eval_template__organization__isnull=True,
                eval_template__workspace__isnull=True,
            ),
            eval_template_id__in={m.template_id for m in metrics.values()},
            eval_template__deleted=False,
            deleted=False,
        )
        newest = (
            visible.filter(eval_template_id=OuterRef("eval_template_id"))
            .order_by("-version_number")
            .values("pk")[:1]
        )
        latest_versions = {
            str(v.eval_template_id): v
            for v in bounded_list(
                visible.filter(pk=Subquery(newest)).only(
                    "id", "eval_template_id", "version_number", *DEFINITION_FIELDS
                ),
                DEFINITION_FIELDS,
            )
        }
    from model_hub.services.eval_version_actions import BoundRuns, version_action

    targets = feedback_targets(runs)
    bound = BoundRuns(runs)
    defs = {}
    for run in runs:
        feedback = targets.get(str(run.id), {}).get("metrics", {})
        keys = comparison_keys(run) if comparison else {}
        for local, pin in _bindings(run).items():
            key = keys[local] if comparison else local
            shape = metric_shape(pin)
            shape["choice_scores"] = (
                pinned_choice_scores(pin, metrics.get(local))
                if shape["output_type"] == "choice"
                else None
            )
            template_id = str(metrics[local].template_id)
            latest = latest_versions.get(template_id)
            entry = defs.setdefault(
                key,
                {
                    "key": key,
                    "name": metrics[local].name,
                    "template_id": template_id,
                    "latest_version": f"v{latest.version_number}" if latest else None,
                    "latest_version_id": str(latest.id) if latest else None,
                    "outdated_runs": [],
                    "version_labels": {},
                    "version_actions": {},
                    "runs": [],
                    "versions": {},
                    "local_metric_ids": {},
                    "uem_ids": {},
                    "feedback_column_ids": {},
                    "type": pin.get("output_type_normalized"),
                    **shape,
                    "pass_threshold": pin.get("pass_threshold"),
                    "direction": shape["higher_is_better"],
                },
            )
            # A catalog can contain different pins; never advertise the first pin's
            # type/direction/threshold/choice map as universal when they disagree.
            for field in (
                "output_type",
                "higher_is_better",
                "pass_threshold",
                "choice_scores",
            ):
                value = pin.get(field) if field == "pass_threshold" else shape[field]
                if entry[field] != value:
                    entry[field] = None
            entry["direction"] = entry["higher_is_better"]
            entry["runs"].append(str(run.id))
            entry["versions"][str(run.id)] = pin["evaluator_version_id"]
            number = pin.get("version_number")
            has_number = type(number) is int and number > 0
            entry["version_labels"][str(run.id)] = version_label(pin)
            if (
                latest
                and has_number
                and number < latest.version_number
                and pin["evaluator_version_id"] != str(latest.id)
                and any(
                    field not in pin or pin[field] != getattr(latest, field)
                    for field in DEFINITION_FIELDS
                )
            ):
                entry["outdated_runs"].append(str(run.id))
            entry["version_actions"][str(run.id)] = version_action(
                run,
                pin,
                metrics[local],
                latest,
                bound=bound,
            )
            entry["local_metric_ids"][str(run.id)] = local
            if local in feedback:
                entry["uem_ids"][str(run.id)] = local
                if feedback[local] is not None:
                    entry["feedback_column_ids"][str(run.id)] = feedback[local]
    for entry in defs.values():
        entry["versions_differ"] = len(set(entry["versions"].values())) > 1
    return list(defs.values())


def native_projection(run):
    from model_hub.models.native_experiment_runs import NativeRunBinding

    if run.experiment_id is None:
        return {}
    if (
        run.task_kind == "external"
        and not NativeRunBinding.objects.filter(
            run_id=run.id,
            snapshot__experiment_id=run.experiment_id,
        ).exists()
    ):
        return {}
    try:
        from model_hub.services.native_run_projection import (
            project_run as project_native_run,
        )
    except ModuleNotFoundError as exc:
        if exc.name != "model_hub.services.native_run_projection":
            raise
        raise ResultsReadError(
            "Native run projection is unavailable; use classic results.", 503
        ) from exc
    try:
        data = project_native_run(run, dataset=run.dataset_version.dataset)
    except RunWriteError as exc:
        raise ResultsReadError("Native run provenance is unavailable", 404) from exc
    if (
        not isinstance(data, dict)
        or str(data.get("run_id")) != str(run.id)
        or str(data.get("dataset_id")) != str(run.dataset_version.dataset_id)
    ):
        raise ResultsReadError("Native projection does not match the authorized run")
    lineage = data.get("iteration") or {}
    if not isinstance(lineage, dict):
        raise ResultsReadError("Native lineage projection is invalid")
    refs = [
        value
        for value in (data.get("parent_run_id"), lineage.get("root_run_id"))
        if value
    ]
    if refs:
        from uuid import UUID

        try:
            refs = [UUID(str(value)) for value in refs]
        except (ValueError, TypeError) as exc:
            raise ResultsReadError("Native lineage identity is invalid") from exc
        checked_runs(run.dataset_version.dataset, refs)
    return data


def planned_tries(plan):
    """The most tries an example of the immutable plan gets; None without a
    plan or with an empty one."""
    if not plan:
        return None
    counts = {}
    for example_id, _ in plan:
        counts[example_id] = counts.get(example_id, 0) + 1
    return max(counts.values())


def _prefetch_recorded_targets(runs):
    prompt_ids = {
        r.prompt_version_id
        for r in runs
        if r.task_kind == "prompt" and r.prompt_version_id
    }
    agent_ids = {
        r.agent_version_id
        for r in runs
        if r.task_kind != "prompt" and r.agent_version_id
    }
    prompt_versions = {}
    if prompt_ids:
        from model_hub.models.run_prompt import PromptVersion

        prompt_versions = {
            v.pk: v
            for v in PromptVersion.no_workspace_objects.filter(pk__in=prompt_ids)
            .select_related("original_template")
            .only("template_version", "original_template", "original_template__name")
        }
    graph_versions = {}
    if agent_ids:
        from agent_playground.models.graph_version import GraphVersion

        graph_versions = {
            v.pk: v
            for v in GraphVersion.no_workspace_objects.filter(pk__in=agent_ids)
            .select_related("graph")
            .only("version_number", "graph", "graph__name")
        }
    return prompt_versions, graph_versions


def recorded_target(run, native, *, prompt_versions=None, graph_versions=None):
    """The prompt or agent version a run made here ran, by name, with the ids
    that open it; None for any other run.

    `native` is the run's native_projection: it already proved the version live
    and in the run's own workspace.
    """
    if native.get("source") != "native":
        return None
    identity = (run.metadata or {}).get("native_identity") or {}
    if identity.get("selected_producer_config_hash") not in (
        None,
        identity.get("native_config_hash"),
    ):
        # It scored answers an earlier configuration gave: its own version and
        # settings did not make them.
        return None
    if run.task_kind == "prompt":
        if prompt_versions is not None:
            version = prompt_versions.get(run.prompt_version_id)
        else:
            from model_hub.models.run_prompt import PromptVersion

            version = (
                PromptVersion.no_workspace_objects.filter(pk=run.prompt_version_id)
                .select_related("original_template")
                .only(
                    "template_version",
                    "original_template",
                    "original_template__name",
                )
                .first()
            )
        if version is None:
            return None
        model = (native.get("config") or {}).get("model") or {}
        template = version.original_template
        return {
            "target_type": "prompt",
            "target": {
                "prompt_id": str(version.original_template_id),
                "prompt_name": template.name if template else None,
                "prompt_version_id": str(version.id),
                "prompt_version_name": version.template_version,
                "model": model.get("name"),
                "model_params": model.get("params") or {},
            },
        }
    if graph_versions is not None:
        graph_version = graph_versions.get(run.agent_version_id)
    else:
        from agent_playground.models.graph_version import GraphVersion

        graph_version = (
            GraphVersion.no_workspace_objects.filter(pk=run.agent_version_id)
            .select_related("graph")
            .only("version_number", "graph", "graph__name")
            .first()
        )
    if graph_version is None:
        return None
    return {
        "target_type": "agent",
        "target": {
            "graph_id": str(graph_version.graph_id),
            "graph_name": graph_version.graph.name,
            "version_id": str(graph_version.id),
            "version_name": f"v{graph_version.version_number}",
        },
    }


def project_run(
    run,
    *,
    include=(),
    counts=None,
    metrics=None,
    progress=None,
    stopped=False,
    summary=None,
    prompt_versions=None,
    graph_versions=None,
):
    meta = run.metadata if isinstance(run.metadata, dict) else {}
    experiment = run.experiment if run.experiment_id else None
    if experiment is not None and (
        experiment.deleted or experiment.dataset_id != run.dataset_version.dataset_id
    ):
        experiment = None
    retired = getattr(run, "_results_retired_evaluators", None)
    native = native_projection(run)
    effective = settings_snapshot(native.get("effective_settings"))
    requested = settings_snapshot(native.get("requested_settings"))
    try:
        plan = _planned(run)
        planned = len(plan)
        # Mirror _select_population's exact compatibility contract, not row
        # counts or mutable execution settings. Never expose plan identities.
        comparison_group = _digest(
            {
                "dataset_version": dataset_version_comparison_key(run),
                "plan": [list(identity) for identity in sorted(plan)],
                "bindings": comparison_signature(run),
            }
        )
        provenance = None
    except RunWriteError:
        plan = None
        planned, provenance = (
            None,
            "Immutable run plan unavailable; open classic results.",
        )
        comparison_group = None
    trials = (effective or {}).get("trials")
    if trials is None and not native:
        # An external run keeps no run settings; its immutable plan says how
        # many tries each example gets. A native run reads its own settings.
        trials = planned_tries(plan)
    if progress is None:
        from model_hub.services.results_grid import progress_by_run

        progress = progress_by_run([run])[str(run.id)]
    if stopped:
        progress = {**progress, "status": ExperimentRun.Status.CANCELLED.label}
    counts = dict(_counts_by_run([run.id])[run.id] if counts is None else counts)
    recorded = sum(counts.values())
    counts["not_started"] = max(planned - recorded, 0) if planned is not None else None
    if run.task_kind == "external" and summary is None:
        summary = result_summaries([run.id], include_scored_total=True)[run.id]
    # A "Your code" run without evaluators uses its uploaded completion counts
    # as its pass rate. When a run has pinned evaluators (HTTP, A2A, MCP, or a
    # scored external run) and none yielded pass/fail verdicts, never report
    # execution completion as 100% success_rate.
    has_evaluators = bool(run.evaluator_versions)
    counted = summary is not None and summary["total"] > 0
    scored = bool(summary and summary.get("scored"))
    rate_total = (
        summary.get("scored_total", summary["total"])
        if summary is not None and scored
        else (summary["total"] if summary is not None else 0)
    )
    has_success_rate = counted and rate_total > 0 and (not has_evaluators or scored)
    result = {
        "success_rate": (
            {"passed": summary["passed"], "total": rate_total}
            if summary is not None and has_success_rate
            else None
        ),
        "latency_p50_ms": summary["median_latency_ms"]
        if summary is not None and counted
        else None,
        "run_id": str(run.id),
        "dataset_id": str(run.dataset_version.dataset_id),
        "experiment_id": str(run.experiment_id) if run.experiment_id else None,
        "experiment_name": experiment.name if experiment is not None else None,
        "experiment_description": experiment.description
        if experiment is not None
        else None,
        "dataset_version_id": str(run.dataset_version_id),
        "comparison_group": comparison_group,
        "dataset_version": {
            "id": str(run.dataset_version_id),
            "content_hash": run.dataset_version.content_hash,
        },
        "ordinal": run.ordinal,
        "label": f"#{run.ordinal}" if run.ordinal else None,
        # The runner script labels its run (metadata.label) and sends no name.
        "name": next(
            (
                meta[key]
                for key in ("name", "label")
                if isinstance(meta.get(key), str) and meta[key].strip()
            ),
            None,
        ),
        "status": ExperimentRun.Status.CANCELLED if stopped else run.status,
        "task_kind": run.task_kind,
        "kind": "quick_test" if meta.get("kind") == "quick_test" else "run",
        "final": meta.get("non_final") is not True and meta.get("kind") != "quick_test",
        "listed": meta.get("kind") != "quick_test",
        "trials": trials,
        "concurrency": (effective or {}).get(
            "concurrency", (effective or {}).get("max_concurrency")
        ),
        "trial_reducer": (effective or {}).get("trial_reducer"),
        "error_policy": (effective or {}).get("error_policy"),
        "requested_settings": requested,
        "effective_settings": effective,
        "availability": {
            "settings": None
            if effective
            else "Persisted effective settings unavailable",
            "provenance": provenance,
            "metrics": None if metrics is not None else "Not requested",
            "evaluators": (
                "Evaluator availability not checked"
                if retired is None
                else "Pinned evaluators retired; historical scores remain readable"
                if retired
                else None
            ),
        },
        "counts": counts,
        "progress": {
            key: value for key, value in progress.items() if key != "first_error"
        },
        # The first failed try's coded sentence (results_grid.first_failure_message).
        "first_error": progress.get("first_error"),
        "metrics": metrics or {},
        "eval_versions": [
            {
                "metric_id": k,
                "evaluator_version_id": v["evaluator_version_id"],
                "retired": k in retired if retired is not None else None,
            }
            for k, v in _bindings(run).items()
        ],
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "created_at": run.created_at,
    }
    for key in (
        "source",
        "output_column_id",
        "native_variant_id",
        "native_config_id",
        "prompt_config_id",
        "agent_config_id",
        "kind",
        "listed",
        "final",
        "label",
        "name",
        "splits",
        "sample",
        "trials",
        "concurrency",
        "trial_reducer",
        "error_policy",
    ):
        if key in native:
            result[key] = native[key]
    from model_hub.services.experiment_recording import recording_state

    result.update(recording_state(run))
    if meta.get("kind") == "quick_test" or result["kind"] == "quick_test":
        result["recorded"] = False
    result["listed"] = result["listed"] and result["recorded"]
    # Keep the saved variant identity so edits never guess from a label or model.
    if run.task_kind == "prompt" and native.get("native_config_id"):
        result["prompt_config_id"] = native["native_config_id"]
    if native.get("availability"):
        result["availability"].update(native["availability"])
    if "config" in include:
        result["config"] = native.get("config") if native else safe_config(run)
    if "target" in include or "config" in include:
        # Under its own name: `target` and `target_type` also feed the keys and
        # version pairs that every read of runs must give alike.
        result["recorded_target"] = recorded_target(
            run,
            native,
            prompt_versions=prompt_versions,
            graph_versions=graph_versions,
        )
    if "lineage" in include:
        result.update(
            parent_run_id=native.get("parent_run_id"),
            iteration=native.get("iteration"),
            parent_run_ids=native.get("parent_run_ids", []),
            evaluation_sources=native.get("evaluation_sources", {}),
        )
        if not native:
            result["availability"]["lineage"] = "No proven canonical lineage"
    return result


def catalog_metrics(runs):
    from model_hub.services.results_grid import assessed_scores

    items = bounded_list(
        ExperimentRunItem.no_workspace_objects.filter(
            run_id__in=[r.id for r in runs], deleted=False
        ).only(
            "run_id",
            "status",
            "score_refs",
            "error",
            "cost",
            "latency_ms",
            "token_usage",
            "metadata",
        ),
        ("score_refs", "error", "token_usage", "metadata"),
    )
    bindings = {str(r.id): _bindings(r) for r in runs}
    keys = {str(r.id): comparison_keys(r) for r in runs}
    values = {str(r.id): {} for r in runs}
    operations = {str(r.id): defaultdict(list) for r in runs}
    for item in items:
        if item.status != "completed" or item.error is not None:
            continue
        rid = str(item.run_id)
        item_meta = item.metadata if isinstance(item.metadata, dict) else {}
        if item_meta.get("carried") is not True:
            ops = operations[rid]
            ops["attempts"].append(1.0)
            for name, value in (
                ("cost", item.cost),
                ("latency_ms", item.latency_ms),
            ):
                if known_number(value) is not None:
                    ops[name].append(float(value))
            usage = item.token_usage if isinstance(item.token_usage, dict) else {}
            prompt_tok = known_number(usage.get("prompt_tokens"))
            completion_tok = known_number(usage.get("completion_tokens"))
            if prompt_tok is not None or completion_tok is not None:
                ops["tokens_recorded"].append(1.0)
                if prompt_tok is not None:
                    ops["prompt"].append(float(prompt_tok))
                if completion_tok is not None:
                    ops["completion"].append(float(completion_tok))
        for key, score in assessed_scores(item.score_refs, bindings[rid]).items():
            if score["status"] == "assessed":
                values[rid].setdefault(keys[rid][key], []).append(score["value"])
    return {
        rid: {
            **{
                key: {
                    "value": sum(v) / len(v),
                    "n": len(v),
                    "rule": "assessed_trial_mean",
                }
                for key, v in groups.items()
            },
            **_operation_metrics(operations[rid]),
        }
        for rid, groups in values.items()
    }


def _operation_metrics(ops):
    """Spend, latency percentiles and tokens recorded by this run's own attempts.

    Carried items (metadata.carried=True) belong to their origin run and are
    excluded so parent + carry-over runs never double-count totals. Each metric
    is served only when every executed attempt recorded it.
    """
    out = {}
    attempts = len(ops["attempts"])
    if attempts == 0:
        return out
    if ops["cost"] and len(ops["cost"]) == attempts:
        out["cost_usd"] = sum(ops["cost"])
    latencies = sorted(ops["latency_ms"]) if len(ops["latency_ms"]) == attempts else []
    for p in (50, 99):
        if latencies:
            out[f"latency_p{p}_s"] = (
                latencies[ceil(p / 100 * len(latencies)) - 1] / 1000
            )
    if len(ops["tokens_recorded"]) == attempts and (ops["prompt"] or ops["completion"]):
        out["tokens"] = {
            "prompt": int(sum(ops["prompt"])),
            "completion": int(sum(ops["completion"])),
        }
    return out


def _stopped_run_ids(qs):
    """Display a cooperative pause only for the run owning the current execution."""
    from model_hub.services.experiment_run_control import _named_runs

    by_experiment = {}
    candidates = qs.filter(
        status__in=[ExperimentRun.Status.QUEUED, ExperimentRun.Status.RUNNING],
        native_binding__variant__control_executions__phase="STOPPED",
    ).distinct()
    for run in candidates.iterator(chunk_size=500):
        entry = by_experiment.setdefault(run.experiment_id, (run.experiment, []))
        entry[1].append(str(run.id))
    stopped = set()
    for experiment, ids in by_experiment.values():
        # Reuse control ownership, including newer/deleted siblings off-page.
        for run_id, entry in _named_runs(experiment, ids).items():
            binding = entry["binding"]
            if binding is not None and binding.phase == "STOPPED":
                stopped.add(run_id)
    return stopped


def list_results_runs(request, dataset_id, query, *, include_unrecorded=False):
    dataset = scoped_dataset(request, dataset_id)
    baseline_id, pin = pinned_baseline(dataset, query.get("baseline"))
    qs = live_runs(dataset)
    version_id = query.get("dataset_version_id", "all")
    if version_id != "all":
        if not DatasetVersion.no_workspace_objects.filter(
            id=version_id,
            dataset=dataset,
            deleted=False,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
        ).exists():
            raise ResultsReadError("Dataset version not found", 404)
        qs = qs.filter(dataset_version_id=version_id)
    if query.get("experiment_id"):
        if not ExperimentsTable.no_workspace_objects.filter(
            id=query["experiment_id"], dataset=dataset, deleted=False
        ).exists():
            raise ResultsReadError("Experiment not found", 404)
        qs = qs.filter(experiment_id=query["experiment_id"])
    if query.get("same_target_as"):
        target = checked_runs(dataset, [query["same_target_as"]])[0]
        if not (target.prompt_version_id or target.agent_version_id):
            raise ResultsReadError("Same-target identity is unavailable for this run")
        qs = qs.filter(
            task_kind=target.task_kind,
            prompt_version_id=target.prompt_version_id,
            agent_version_id=target.agent_version_id,
        )
    if query.get("search"):
        qs = qs.filter(
            Q(metadata__name__icontains=query["search"])
            | Q(experiment__name__icontains=query["search"])
        )
    include = query.get("include", [])
    if "quick_tests" not in include:
        qs = qs.filter(Q(metadata__kind__isnull=True) | ~Q(metadata__kind="quick_test"))
        if not include_unrecorded:
            qs = qs.filter(
                Q(metadata___futureagi_run_write__recording__recorded__isnull=True)
                | ~Q(metadata___futureagi_run_write__recording__recorded=False)
            )
    stopped = _stopped_run_ids(qs)
    if query.get("status"):
        selected = Q(status__in=query["status"]) & ~Q(id__in=stopped)
        if ExperimentRun.Status.CANCELLED in query["status"]:
            selected |= Q(id__in=stopped)
        qs = qs.filter(selected)
    count = qs.count()
    limit, offset = query.get("limit", 500), query.get("offset", 0)
    page_ids = list(
        qs.order_by(
            F("ordinal").desc(nulls_last=True), "-created_at", "-id"
        ).values_list("id", flat=True)[offset : offset + limit]
    )
    runs = checked_runs(dataset, page_ids)
    from model_hub.services.results_grid import progress_by_run

    progress = progress_by_run(runs)
    counts = _counts_by_run([r.id for r in runs])
    summaries = result_summaries(
        [r.id for r in runs if r.task_kind == "external"],
        include_scored_total=True,
    )
    metrics = catalog_metrics(runs) if "metrics" in include else {}
    chosen = None
    if baseline_id:
        chosen = next((r for r in runs if str(r.id) == baseline_id), None)
        if chosen is None:
            chosen = checked_runs(dataset, [baseline_id])[0]
    prompt_versions = None
    graph_versions = None
    if "target" in include or "config" in include:
        prefetch_runs = (
            [*runs, chosen]
            if chosen is not None and all(r.id != chosen.id for r in runs)
            else runs
        )
        prompt_versions, graph_versions = _prefetch_recorded_targets(prefetch_runs)
    baseline_run = None
    if chosen is not None:
        chosen_metrics = metrics.get(baseline_id)
        if "metrics" in include and chosen_metrics is None:
            chosen_metrics = catalog_metrics([chosen]).get(baseline_id)
        baseline_run = project_run(
            chosen,
            include=include,
            counts=counts.get(chosen.id),
            metrics=chosen_metrics,
            progress=progress.get(baseline_id),
            summary=summaries.get(chosen.id),
            prompt_versions=prompt_versions,
            graph_versions=graph_versions,
        )
    baseline = baseline_payload(pin if pin and str(pin.run_id) == baseline_id else None)
    baseline.update(
        run_id=baseline_id,
        source="url" if query.get("baseline") else "pinned" if pin else "none",
        baseline_run_id=baseline_id,
        label=baseline_run["label"] if baseline_run else None,
    )
    more = offset + len(runs) < count
    return {
        "count": count,
        "results": [
            project_run(
                r,
                include=include,
                counts=counts[r.id],
                metrics=metrics.get(str(r.id)),
                progress=progress[str(r.id)],
                stopped=str(r.id) in stopped,
                summary=summaries.get(r.id),
                prompt_versions=prompt_versions,
                graph_versions=graph_versions,
            )
            for r in runs
        ],
        "baseline": baseline,
        "pinned_run_id": str(pin.run_id) if pin else None,
        "baseline_run_id": baseline_id,
        "baseline_run": baseline_run,
        "metric_defs": metric_definitions(runs, comparison=True),
        "limit": limit,
        "offset": offset,
        "has_more": more,
        "next": offset + len(runs) if more else None,
        "scope": {"population": count, "complete": not more},
    }


def experiment_runs_detail(request, experiment, *, limit=500, offset=0):
    page = list_results_runs(
        request,
        experiment.dataset_id,
        {
            "experiment_id": experiment.id,
            "include": ["config", "lineage", "target"],
            "limit": min(max(limit, 1), 500),
            "offset": max(offset, 0),
        },
        include_unrecorded=True,
    )
    # The run list carries only the immutable version id. Add the display
    # number in one bulk query, matching leaderboard enrichment.
    from model_hub.services.leaderboard_fields import enrich_dataset_version_numbers

    enrich_dataset_version_numbers(experiment.dataset, page["results"])
    return {
        "runs": page["results"],
        "runs_total": page["count"],
        "runs_has_more": page["has_more"],
        "runs_next": page["next"],
    }


def detail_results_projection(request, experiment, *, limit=500, offset=0):
    """Keep GET errors; admitted mutations get null optional Results, not failure."""
    from tfc.routers import force_primary

    if request is None:
        raise ResultsReadError("Authenticated Results request context is required", 503)
    try:
        with force_primary():
            return {
                **experiment_runs_detail(
                    request, experiment, limit=limit, offset=offset
                ),
                "runs_availability": {"available": True, "status": 200, "reason": None},
            }
    except ResultsReadError as exc:
        if request.method not in {"POST", "PUT", "PATCH"}:
            raise
        return {
            "runs": None,
            "runs_total": None,
            "runs_has_more": None,
            "runs_next": None,
            "runs_availability": {
                "available": False,
                "status": exc.status,
                "reason": str(exc),
            },
        }
