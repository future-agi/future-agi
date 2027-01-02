"""Admission-only evaluator equivalence; local pins remain authorization keys."""

import json
import re
from collections import Counter
from copy import copy

from django.db.models import Count

from evaluations.run_settings import run_settings
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.develop_dataset import Column
from model_hub.services.evaluator_effective_settings import (
    InheritedSettings,
    effective_settings,
)
from model_hub.services.experiment_run_writes import RunWriteError, _digest
from model_hub.services.persisted_run_comparison import _bindings

_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


def _column_labels(metrics):
    """{dataset id: {column id: label}} for the columns the metrics' settings name.

    Every experiment copies its dataset's columns under new ids, so a setting that
    names a column is compared by the column's name. When a dataset has two live
    columns of one name, the label also says which one (the source column's id, the
    same in every copy), so two different columns are never taken for one.
    """
    ids = {
        metric.id: {
            token.lower() for token in _UUID.findall(json.dumps(metric.config or {}))
        }
        for metric in metrics
    }
    wanted = set().union(*ids.values()) if ids else set()
    datasets = {metric.dataset_id for metric in metrics if ids[metric.id]}
    if not wanted:
        return {}
    columns = list(
        Column._base_manager.filter(id__in=wanted, dataset_id__in=datasets).values_list(
            "id", "dataset_id", "name", "source_id", "dataset__source"
        )
    )
    shared_names = {
        (row["dataset_id"], row["name"])
        for row in Column._base_manager.filter(
            dataset_id__in={column[1] for column in columns},
            name__in={column[2] for column in columns},
            deleted=False,
        )
        .order_by()
        .values("dataset_id", "name")
        .annotate(n=Count("id"))
        .filter(n__gt=1)
    }
    labels: dict = {}
    for column_id, dataset_id, name, source_id, dataset_source in columns:
        label = f"column:{name}"
        if (dataset_id, name) in shared_names:
            copied = dataset_source == DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value
            label = f"{label}#{(copied and source_id) or column_id}"
        labels.setdefault(dataset_id, {})[str(column_id)] = label
    return labels


def _named(value, labels):
    """``value`` with each dataset column id written as its label."""
    if isinstance(value, dict):
        return {
            _named(key, labels): _named(item, labels) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_named(item, labels) for item in value]
    if isinstance(value, str):
        return _UUID.sub(
            lambda match: labels.get(match.group().lower(), match.group()), value
        )
    return value


def _is_pinned(metric, version):
    return metric.pinned_version_id == version.id and not version.deleted


def _identity(metric, version, labels, inherited=None):
    """What makes two bindings one evaluator, however each of them was saved.

    ``inherited`` is what ``version`` gives a binding that names no setting; pass
    it to compare many bindings of one version without reading it again.
    """
    from model_hub.services.native_run_binding import native_evaluator_definition

    pinned = _is_pinned(metric, version)
    if inherited is None:
        inherited = InheritedSettings(metric.template, version, pinned=pinned)
    # Compare run settings, not credentials or references held in credential
    # fields. Copies preserve the original objects and local integrity hashes.
    metric = copy(metric)
    metric.config = run_settings(metric.config)
    if columns := labels.get(metric.dataset_id):
        metric.config = _named(metric.config, columns)
    # The wizard, the drawer and the API each save one evaluator their own way:
    # compare what runs, not what was sent. Only this copy is rewritten.
    settings = effective_settings(metric, inherited)
    metric.config = settings.config
    metric.model = settings.model
    metric.error_localizer = settings.error_localizer
    metric.template = copy(metric.template)
    metric.template.config = run_settings(metric.template.config)
    version = copy(version)
    version.config_snapshot = run_settings(version.config_snapshot)
    return {
        "schema": 1,
        "template_id": str(metric.template_id),
        # The template is reusable, while the user metric is created once per
        # experiment.  Keep the display/eval name in the immutable identity so
        # two differently named bindings of the same template do not collapse
        # into one comparison column.
        "eval_name": _eval_name(metric),
        "evaluator_version_id": str(version.id),
        "version_number": version.version_number,
        "definition_hash": native_evaluator_definition(metric, version),
        "settings_hash": _digest(metric.config),
        "model_hash": _digest(metric.model),
        "explicit_pin": pinned,
    }


def _eval_name(metric):
    return (metric.name or "").strip()


def _recorded_key(identity, dataset):
    """The key the dataset's earlier runs already compare this evaluator under.

    Reusing it keeps one key when the metric it names was since edited or deleted.
    """
    from model_hub.models.experiments import ExperimentRun

    pins = (
        ExperimentRun.no_workspace_objects.filter(
            deleted=False,
            dataset_version__dataset_id=dataset.id,
            evaluator_versions__contains=[{"comparison": {"identity": identity}}],
        )
        .order_by("created_at", "id")
        .values_list("evaluator_versions", flat=True)
        .first()
    )
    for pin in pins or []:
        saved = _comparison(pin)
        if saved is not None and saved["identity"] == identity:
            return saved["metric_id"]
    return None


def _seal(pin, comparison):
    local = {key: value for key, value in pin.items() if key != "comparison"}
    settings = local.get("binding_config")
    if isinstance(settings, dict) and set(settings) != {"sha256"}:
        local["binding_config"] = run_settings(settings)
    return _digest({"local_pin": local, "comparison": comparison})


def with_comparison_identity(pin, metric, version, dataset):
    """Called only after the writer authorizes the local metric and version.

    A snapshot gets a source alias only for an exactly equivalent authorized
    source binding, resolved at admission. No row-order joins, mutable read-time
    inference, or acceptance of snapshot metrics by external writers. A binding
    without a match keeps its local key and cannot align with a source metric.
    Every execution-affecting field still participates in equality, as it runs
    and not as it was sent; a dataset column counts by its name, because each
    experiment copies the columns.
    The writer must finalize the complete set before persisting any of these pins.
    """
    from model_hub.models.evals_metric import EvalTemplateVersion, UserEvalMetric
    from model_hub.services.recorded_evaluators import is_definition

    # Every experiment gets its own UserEvalMetric row, even when it points at
    # the same template, name and runtime configuration. Resolve one stable
    # source metric across the tenant so those rows share a comparison column.
    # The identity contains the pinned version and all execution-affecting
    # settings, so genuinely different evaluator versions/configurations remain
    # separate. The oldest equivalent wins, so a metric created later never
    # moves the key that earlier runs were recorded under.
    candidates = [
        source
        for source in UserEvalMetric.no_workspace_objects.select_related(
            "template", "pinned_version"
        )
        .filter(
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
            template_id=metric.template_id,
            deleted=False,
        )
        .order_by("created_at", "id")
        if _eval_name(source) == _eval_name(metric)
    ]
    labels = _column_labels([metric, *candidates])
    inherited: dict = {}

    def identity_of(binding):
        pinned = _is_pinned(binding, version)
        if pinned not in inherited:
            inherited[pinned] = InheritedSettings(
                metric.template, version, pinned=pinned
            )
        return _identity(binding, version, labels, inherited[pinned])

    identity = identity_of(metric)
    key = _recorded_key(identity, dataset)
    if key is not None:
        return {**pin, "comparison": {"metric_id": key, "identity": identity}}
    resolved_default = None
    if metric.pinned_version_id is None:
        # Without a saved version it may use, every unpinned binding here runs the
        # same definition of the template, which has no row to look up.
        resolved_default = (
            version
            if is_definition(version)
            else EvalTemplateVersion.objects.resolve_for_metric(metric)
        )
    for source in candidates:
        resolved = (
            source.pinned_version
            if source.pinned_version_id is not None
            else resolved_default
        )
        if (
            resolved is not None
            and resolved.id == version.id
            and identity_of(source) == identity
        ):
            key = str(source.id)
            break
    return {
        **pin,
        "comparison": {"metric_id": key or str(metric.id), "identity": identity},
    }


def finalize_comparison_identities(pins, *, taken=()):
    """Seal new pins only after resolving aliases across the full admitted set.

    A run needs one key per pin. Pins whose aliases collide, with each other or
    with ``taken`` (the keys already sealed on the run they join), fall back to
    their own local ids. A local id can itself be another pin's alias, so this
    repeats until every key is unique; each round leaves fewer aliases. Replayed
    pins never enter this helper; reads use the saved mapping without live
    inference.
    """
    keys = [pin["comparison"]["metric_id"] for pin in pins]
    while True:
        counts = Counter(keys)
        resolved = [
            pin["metric_id"] if counts[key] > 1 or key in taken else key
            for pin, key in zip(pins, keys, strict=True)
        ]
        if resolved == keys:
            break
        keys = resolved
    result = []
    for pin, key in zip(pins, keys, strict=True):
        # A pin that joins a finished run is sealed twice; its first seal must
        # not enter the second, since reads check the seal without it.
        comparison = {"metric_id": key, "identity": pin["comparison"]["identity"]}
        result.append(
            {
                **pin,
                "comparison": {**comparison, "seal": _seal(pin, comparison)},
            }
        )
    return result


def _comparison(pin):
    saved = pin.get("comparison")
    if not isinstance(saved, dict) or set(saved) != {"metric_id", "identity", "seal"}:
        return None
    comparison = {key: saved[key] for key in ("metric_id", "identity")}
    if saved["seal"] != _seal(pin, comparison):
        return None
    return comparison


def comparison_keys(run):
    """Use only admitted aliases; unknown historical evidence stays literal."""
    keys = {}
    for local, pin in _bindings(run).items():
        saved = _comparison(pin)
        keys[local] = saved["metric_id"] if saved else local
    if len(set(keys.values())) != len(keys):
        raise RunWriteError("evaluator comparison mapping is ambiguous")
    return keys


def comparison_signature(run):
    keys = comparison_keys(run)
    result = {}
    for local, pin in _bindings(run).items():
        saved = _comparison(pin)
        result[keys[local]] = saved["identity"] if saved else pin
    return result


def comparison_trial(item, number, run, bindings):
    """Validate ALL local score references before mapping any display key."""
    from model_hub.services.results_grid import trial_record

    trial = trial_record(item, number, run, _bindings(run))
    keys = comparison_keys(run)
    trial["scores"] = {keys[key]: value for key, value in trial["scores"].items()}
    return trial


def project_selection(selection, runs):
    """Rows are already locally validated. Never rewrite items, pins or receipts."""
    for run in runs:
        rid = str(run.id)
        keys = comparison_keys(run)
        selection.bindings[rid] = {
            keys[key]: pin for key, pin in selection.bindings[rid].items()
        }
        for row in selection.rows:
            cell = row["results"].get(rid)
            if cell is None:
                continue
            for scored in [cell, *cell["trials_detail"]]:
                scored["scores"] = {
                    keys[key]: value for key, value in scored["scores"].items()
                }
