"""Immutable frozen experiment results snapshots and regression diff comparison.

Snapshots are stored inside the existing ``ExperimentsTable.run_metadata`` JSON
field (zero schema migrations) with canonical SHA-256 content digests so later
runs, rescores, or dataset edits never mutate a frozen snapshot.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

FROZEN_SNAPSHOTS_KEY = "frozen_results_snapshots"
MAX_SNAPSHOTS_PER_EXPERIMENT = 50
MAX_LABEL_LENGTH = 160
MAX_FROZEN_ROWS = 5000
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
DEFAULT_NOISE_THRESHOLD = 0.01


class FrozenResultsError(ValueError):
    """Typed failure for frozen snapshot creation, lookup, scoping, or diffing."""

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def compute_snapshot_digest(payload: Any) -> str:
    """Return a deterministic SHA-256 hex digest for canonical JSON content."""
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _snapshot_digest_payload(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "experiment_id": snapshot.get("experiment_id"),
        "run_id": snapshot.get("run_id"),
        "dataset_version_id": snapshot.get("dataset_version_id"),
        "metrics": snapshot.get("metrics", {}),
        "rows": snapshot.get("rows", []),
    }


def verify_snapshot_integrity(snapshot: Mapping[str, Any]) -> bool:
    """Return True when the snapshot's stored SHA-256 matches its content."""
    if not isinstance(snapshot, Mapping):
        return False
    stored = snapshot.get("digest_sha256")
    if not isinstance(stored, str) or len(stored) != 64:
        return False
    expected = compute_snapshot_digest(_snapshot_digest_payload(snapshot))
    return hmac.compare_digest(stored, expected)


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    return None


def _normalize_score_entry(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        val = _finite_float(raw.get("value", raw.get("score")))
        passed_raw = raw.get("passed")
        passed = passed_raw if isinstance(passed_raw, bool) else None
        status = str(
            raw.get("status")
            or ("assessed" if val is not None or passed is not None else "not_assessed")
        )
        out: dict[str, Any] = {
            "value": val,
            "passed": passed,
            "status": status,
        }
        if raw.get("explanation") is not None:
            out["explanation"] = str(raw["explanation"])
        return out
    if isinstance(raw, bool):
        return {
            "value": 1.0 if raw else 0.0,
            "passed": raw,
            "status": "assessed",
        }
    val = _finite_float(raw)
    return {
        "value": val,
        "passed": None,
        "status": "assessed" if val is not None else "not_assessed",
    }


def normalize_frozen_rows(
    rows: Iterable[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Deep-copy and normalize result rows into an immutable canonical shape."""
    if rows is None:
        return []
    normalized: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise FrozenResultsError("Each result row must be an object.")
        example_id = row.get("example_id", row.get("id"))
        if example_id is None or str(example_id).strip() == "":
            raise FrozenResultsError(f"Row at index {idx} is missing example_id.")
        raw_scores = row.get("scores")
        scores: dict[str, dict[str, Any]] = {}
        if isinstance(raw_scores, Mapping):
            for metric_key in sorted(raw_scores):
                scores[str(metric_key)] = _normalize_score_entry(raw_scores[metric_key])
        entry: dict[str, Any] = {
            "example_id": str(example_id),
            "status": str(row.get("status") or "completed"),
            "scores": scores,
        }
        for optional_key in ("input", "output", "expected", "latency_ms", "row_order"):
            if optional_key in row and row[optional_key] is not None:
                entry[optional_key] = deepcopy(row[optional_key])
        normalized.append(entry)
    return normalized


def _direction(value: Any) -> str | None:
    """A stored direction: None when the evaluator declares none, else lower or higher."""
    return value if value is None or value == "lower" else "higher"


def _derive_metrics_from_rows(
    rows: list[dict[str, Any]],
    direction_hints: Mapping[str, str | None] | None = None,
    label_hints: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        for metric_key, score_entry in row.get("scores", {}).items():
            buckets.setdefault(metric_key, []).append(score_entry)
    derived: dict[str, dict[str, Any]] = {}
    for metric_key in sorted(buckets):
        entries = buckets[metric_key]
        nums = [e["value"] for e in entries if e.get("value") is not None]
        passes = [e["passed"] for e in entries if isinstance(e.get("passed"), bool)]
        mean_score = round(sum(nums) / len(nums), 6) if nums else None
        pass_rate = (
            round(sum(1 for p in passes if p) / len(passes), 6) if passes else None
        )
        direction = (direction_hints or {}).get(metric_key, "higher")
        label = (label_hints or {}).get(metric_key, metric_key)
        derived[metric_key] = {
            "key": metric_key,
            "label": str(label),
            "score": mean_score,
            "pass_rate": pass_rate,
            "direction": _direction(direction),
            "count": len(nums) if nums else len(passes),
        }
    return derived


def normalize_frozen_metrics(
    metrics: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None,
    rows: list[dict[str, Any]],
    *,
    direction_hints: Mapping[str, str | None] | None = None,
    label_hints: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Deep-copy and normalize per-evaluator aggregate metric summaries."""
    if metrics is None:
        return _derive_metrics_from_rows(
            rows, direction_hints=direction_hints, label_hints=label_hints
        )
    entries: dict[str, Mapping[str, Any] | Any] = {}
    if isinstance(metrics, Mapping):
        for k, v in metrics.items():
            entries[str(k)] = v
    else:
        for item in metrics:
            if not isinstance(item, Mapping):
                raise FrozenResultsError("Each metric summary must be an object.")
            k = item.get("key", item.get("metric_key", item.get("name")))
            if not k:
                raise FrozenResultsError("Metric summary is missing key.")
            entries[str(k)] = item
    if not entries:
        return _derive_metrics_from_rows(
            rows, direction_hints=direction_hints, label_hints=label_hints
        )
    normalized: dict[str, dict[str, Any]] = {}
    for key in sorted(entries):
        raw = entries[key]
        if isinstance(raw, Mapping):
            score = _finite_float(raw.get("score", raw.get("value", raw.get("mean"))))
            pass_rate = _finite_float(raw.get("pass_rate"))
            direction = _direction(
                raw["direction"]
                if "direction" in raw
                else (direction_hints or {}).get(key, "higher")
            )
            label = (
                raw.get("label") or raw.get("name") or (label_hints or {}).get(key, key)
            )
            count = raw.get("count")
            normalized[key] = {
                "key": key,
                "label": str(label),
                "score": round(score, 6) if score is not None else None,
                "pass_rate": round(pass_rate, 6) if pass_rate is not None else None,
                "direction": direction,
                "count": int(count)
                if isinstance(count, int) and not isinstance(count, bool)
                else len(rows),
            }
        else:
            score = _finite_float(raw)
            direction = (direction_hints or {}).get(key, "higher")
            label = (label_hints or {}).get(key, key)
            normalized[key] = {
                "key": key,
                "label": str(label),
                "score": round(score, 6) if score is not None else None,
                "pass_rate": None,
                "direction": _direction(direction),
                "count": len(rows),
            }
    return normalized


def _actor_label(actor: Any) -> str:
    if actor is None:
        return "System"
    if isinstance(actor, str):
        return actor.strip() or "System"
    for attr in ("name", "full_name", "email", "username"):
        val = getattr(actor, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    actor_id = getattr(actor, "id", None)
    return str(actor_id) if actor_id is not None else "System"


def check_experiment_tenant_scope(
    experiment: Any,
    *,
    organization_id: Any,
    workspace_id: Any = None,
    workspace_is_default: bool = False,
) -> bool:
    """Verify ``experiment`` belongs to the caller's organization and workspace.

    Raises ``FrozenResultsError(..., status_code=404)`` on any mismatch so
    cross-tenant existence is never disclosed.
    """
    if experiment is None or getattr(experiment, "deleted", False):
        raise FrozenResultsError("Experiment not found", status_code=404)
    dataset = getattr(experiment, "dataset", None)
    if dataset is None or getattr(dataset, "deleted", False):
        raise FrozenResultsError("Experiment not found", status_code=404)
    if organization_id is None:
        raise FrozenResultsError("Experiment not found", status_code=404)
    if str(getattr(dataset, "organization_id", None)) != str(organization_id):
        raise FrozenResultsError("Experiment not found", status_code=404)
    ds_ws_id = getattr(dataset, "workspace_id", None)
    if workspace_id is None:
        raise FrozenResultsError("Experiment not found", status_code=404)
    if ds_ws_id is None:
        if not workspace_is_default:
            raise FrozenResultsError("Experiment not found", status_code=404)
    elif str(ds_ws_id) != str(workspace_id):
        raise FrozenResultsError("Experiment not found", status_code=404)
    return True


def _pinned_evaluators(
    runs: Iterable[Any], organization_id: Any
) -> dict[str, dict[str, dict[str, Any]]]:
    """{run id: {metric id: {"label", "direction"}}} of the evaluators each run pinned.

    The grid's own reading: the evaluator's name, and the direction its pin
    declares (None when it declares none). A run whose pins cannot be read has
    no entry, so its snapshot still opens.
    """
    from django.db.models import Q

    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.services.experiment_run_writes import RunWriteError
    from model_hub.services.persisted_run_comparison import _bindings
    from model_hub.services.results_root_causes import pinned_metric_direction

    pins: dict[str, dict[str, Any]] = {}
    for run in runs:
        try:
            pins[str(run.id)] = _bindings(run)
        except RunWriteError:
            continue
    metric_ids = {metric_id for bindings in pins.values() for metric_id in bindings}
    # The base manager: a run keeps naming an evaluator that was deleted since.
    names = {}
    if metric_ids:
        names = {
            str(metric_id): name
            for metric_id, name in UserEvalMetric._base_manager.filter(
                Q(organization_id=organization_id) | Q(organization_id__isnull=True),
                id__in=metric_ids,
            ).values_list("id", "name")
        }
    directions = {True: "higher", False: "lower", None: None}
    return {
        run_id: {
            metric_id: {
                "label": names.get(metric_id) or metric_id,
                "direction": directions[pinned_metric_direction(pin)],
            }
            for metric_id, pin in bindings.items()
        }
        for run_id, bindings in pins.items()
    }


def with_evaluator_names(
    experiment: Any, snapshots: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The snapshots as the page reads them: evaluators by name and direction.

    A snapshot frozen before these were stored labels each evaluator with its
    id and calls every one "higher is better". Only this copy is filled in, from
    the pins of the run it froze; the stored snapshot and its digest stay as is.
    """

    def unnamed(snapshot):
        metrics = snapshot.get("metrics")
        return [
            (key, metric)
            for key, metric in (metrics.items() if isinstance(metrics, Mapping) else ())
            if isinstance(metric, dict) and metric.get("label") == key
        ]

    run_ids = {
        str(snapshot["run_id"])
        for snapshot in snapshots
        if snapshot.get("run_id") and unnamed(snapshot)
    }
    if not run_ids:
        return snapshots
    from model_hub.models.experiments import ExperimentRun

    # The base manager: a snapshot outlives its run, deleted or not.
    pinned = _pinned_evaluators(
        ExperimentRun._base_manager.filter(
            experiment_id=experiment.id, id__in=run_ids
        ).only("id", "evaluator_versions"),
        experiment.dataset.organization_id,
    )
    for snapshot in snapshots:
        known = pinned.get(str(snapshot.get("run_id")), {})
        for key, metric in unnamed(snapshot):
            metric.update(known.get(key, {}))
    return snapshots


def extract_run_rows_and_metrics(
    run: Any,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Extract normalized rows and aggregate metrics from a persisted ExperimentRun."""
    if run is None:
        return [], {}
    from model_hub.models.experiments import ExperimentRunItem

    items = ExperimentRunItem.no_workspace_objects.filter(
        run_id=run.id, deleted=False
    ).order_by("example_id", "trial_number", "id")
    by_example: dict[str, dict[str, Any]] = {}
    score_buckets: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for item in items:
        ex_id = str(item.example_id)
        if ex_id not in by_example:
            by_example[ex_id] = {
                "example_id": ex_id,
                "status": item.status,
                "input": deepcopy(item.input),
                "output": deepcopy(item.output),
                "expected": deepcopy(item.expected),
                "latency_ms": item.latency_ms,
                "scores": {},
            }
        refs = item.score_refs if isinstance(item.score_refs, list) else []
        for ref in refs:
            if not isinstance(ref, Mapping):
                continue
            metric_key = str(ref.get("metric_id") or ref.get("name") or "").strip()
            if not metric_key:
                continue
            score_buckets.setdefault(ex_id, {}).setdefault(metric_key, []).append(
                _normalize_score_entry(ref)
            )
    rows: list[dict[str, Any]] = []
    for ex_id, entry in by_example.items():
        scores: dict[str, dict[str, Any]] = {}
        for metric_key, bucket in sorted(score_buckets.get(ex_id, {}).items()):
            vals = [b["value"] for b in bucket if b.get("value") is not None]
            passes = [b["passed"] for b in bucket if isinstance(b.get("passed"), bool)]
            mean_val = round(sum(vals) / len(vals), 6) if vals else None
            passed = (sum(1 for p in passes if p) > len(passes) / 2) if passes else None
            scores[metric_key] = {
                "value": mean_val,
                "passed": passed,
                "status": "assessed"
                if mean_val is not None or passed is not None
                else "not_assessed",
            }
        entry["scores"] = scores
        rows.append(entry)
    organization_id = run.dataset_version.dataset.organization_id
    pinned = _pinned_evaluators([run], organization_id).get(str(run.id), {})
    metrics = _derive_metrics_from_rows(
        rows,
        direction_hints={key: entry["direction"] for key, entry in pinned.items()},
        label_hints={key: entry["label"] for key, entry in pinned.items()},
    )
    return rows, metrics


def freeze_experiment_results(
    experiment: Any,
    run: Any = None,
    *,
    label: str = "",
    rows: Iterable[Mapping[str, Any]] | None = None,
    metrics: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None = None,
    actor: Any = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Create an immutable, SHA-256-digested frozen snapshot on ``experiment``."""
    if experiment is None:
        raise FrozenResultsError("Experiment is required.", status_code=400)
    if run is not None and getattr(run, "experiment_id", None) not in (
        None,
        experiment.id,
    ):
        raise FrozenResultsError(
            "Run does not belong to this experiment.", status_code=400
        )

    cleaned_label = str(label or "").strip()
    if len(cleaned_label) > MAX_LABEL_LENGTH:
        raise FrozenResultsError(
            f"Snapshot label must be at most {MAX_LABEL_LENGTH} characters."
        )

    extracted_metrics: Mapping[str, Any] | None = None
    if run is not None:
        # Provenance integrity: when a real run is bound to a frozen
        # snapshot, rows and metrics MUST come strictly from server-side run
        # extraction; callers can never forge custom rows/metrics under a run_id.
        if rows is not None or metrics is not None:
            raise FrozenResultsError(
                "Custom rows or metrics cannot be supplied when freezing a run.",
                status_code=400,
            )
        extracted_rows, extracted_metrics = extract_run_rows_and_metrics(run)
        frozen_rows = normalize_frozen_rows(extracted_rows)
        frozen_metrics = normalize_frozen_metrics(extracted_metrics, frozen_rows)
    else:
        frozen_rows = normalize_frozen_rows(rows)
        frozen_metrics = normalize_frozen_metrics(metrics, frozen_rows)

    if len(frozen_rows) > MAX_FROZEN_ROWS:
        raise FrozenResultsError(
            f"Frozen snapshot exceeds maximum row limit of {MAX_FROZEN_ROWS}.",
            status_code=400,
        )

    now = datetime.now(UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    default_label = f"Snapshot {now.strftime('%Y-%m-%d %H:%M UTC')}"

    experiment_id_str = str(experiment.id)
    run_id_str = str(run.id) if run is not None else None
    ds_ver_id = getattr(run, "dataset_version_id", None) if run is not None else None
    ds_ver_str = str(ds_ver_id) if ds_ver_id is not None else None

    digest_payload = {
        "experiment_id": experiment_id_str,
        "run_id": run_id_str,
        "dataset_version_id": ds_ver_str,
        "metrics": frozen_metrics,
        "rows": frozen_rows,
    }
    digest = compute_snapshot_digest(digest_payload)

    snapshot: dict[str, Any] = {
        "snapshot_id": f"frz_{uuid4().hex[:16]}",
        "experiment_id": experiment_id_str,
        "run_id": run_id_str,
        "dataset_version_id": ds_ver_str,
        "label": cleaned_label or default_label,
        "frozen": True,
        "created_at": now_iso,
        "created_by": _actor_label(actor),
        "digest_sha256": digest,
        "short_sha": digest[:12],
        "row_count": len(frozen_rows),
        "metrics": frozen_metrics,
        "rows": frozen_rows,
    }
    encoded_size = len(_canonical_json(snapshot).encode("utf-8"))
    if encoded_size > MAX_SNAPSHOT_BYTES:
        raise FrozenResultsError(
            f"Frozen snapshot payload ({encoded_size} bytes) exceeds limit of {MAX_SNAPSHOT_BYTES} bytes.",
            status_code=413,
        )

    existing_meta = (
        deepcopy(dict(experiment.run_metadata))
        if isinstance(getattr(experiment, "run_metadata", None), Mapping)
        else {}
    )
    existing_list = existing_meta.get(FROZEN_SNAPSHOTS_KEY)
    snapshots = list(existing_list) if isinstance(existing_list, list) else []
    # Snapshots are immutable baselines, so a full list refuses the new one
    # instead of silently dropping the oldest (which could be the baseline a
    # regression check compares against).
    if len(snapshots) >= MAX_SNAPSHOTS_PER_EXPERIMENT:
        raise FrozenResultsError(
            f"This experiment already has {MAX_SNAPSHOTS_PER_EXPERIMENT} frozen "
            "snapshots, the most it can keep.",
            status_code=409,
        )
    snapshots.append(deepcopy(snapshot))
    existing_meta[FROZEN_SNAPSHOTS_KEY] = snapshots
    experiment.run_metadata = existing_meta

    if persist and hasattr(experiment, "save"):
        experiment.save(update_fields=["run_metadata"])

    return deepcopy(snapshot)


def list_frozen_snapshots(experiment: Any) -> list[dict[str, Any]]:
    """Return all frozen snapshots on ``experiment`` newest-first (deep-copied)."""
    if experiment is None:
        return []
    meta = getattr(experiment, "run_metadata", None)
    if not isinstance(meta, Mapping):
        return []
    raw = meta.get(FROZEN_SNAPSHOTS_KEY)
    if not isinstance(raw, list):
        return []
    return [deepcopy(item) for item in reversed(raw) if isinstance(item, Mapping)]


def get_frozen_snapshot(experiment: Any, snapshot_id: str) -> dict[str, Any] | None:
    """Return one frozen snapshot verbatim by ``snapshot_id`` (deep-copied)."""
    if not snapshot_id:
        return None
    meta = getattr(experiment, "run_metadata", None)
    if not isinstance(meta, Mapping):
        return None
    raw = meta.get(FROZEN_SNAPSHOTS_KEY)
    if not isinstance(raw, list):
        return None
    target = str(snapshot_id)
    for item in raw:
        if isinstance(item, Mapping) and str(item.get("snapshot_id")) == target:
            return deepcopy(dict(item))
    return None


def _classify_signed_delta(
    delta: float | None,
    *,
    direction: str | None,
    noise_threshold: float,
) -> str:
    if delta is None:
        return "within_noise"
    if direction is None and abs(delta) > noise_threshold:
        # The evaluator never said which way is better.
        return "changed"
    signed = delta if direction != "lower" else -delta
    if signed > noise_threshold:
        return "improved"
    if signed < -noise_threshold:
        return "regressed"
    return "within_noise"


def diff_against_frozen_snapshot(
    snapshot: Mapping[str, Any],
    candidate_rows: Iterable[Mapping[str, Any]] | None,
    candidate_metrics: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None = None,
    *,
    noise_threshold: float = DEFAULT_NOISE_THRESHOLD,
) -> dict[str, Any]:
    """Compute deterministic regression diff between an immutable snapshot and a candidate run."""
    if not isinstance(snapshot, Mapping):
        raise FrozenResultsError("A frozen snapshot is required.")
    threshold = _finite_float(noise_threshold)
    if threshold is None or threshold < 0:
        raise FrozenResultsError(
            "noise_threshold must be a non-negative finite number."
        )

    base_rows = normalize_frozen_rows(snapshot.get("rows"))
    cand_rows = normalize_frozen_rows(candidate_rows)

    base_metrics_raw = snapshot.get("metrics")
    base_metrics = normalize_frozen_metrics(base_metrics_raw, base_rows)
    direction_hints = {k: v.get("direction", "higher") for k, v in base_metrics.items()}
    label_hints = {k: v.get("label", k) for k, v in base_metrics.items()}
    cand_metrics = normalize_frozen_metrics(
        candidate_metrics,
        cand_rows,
        direction_hints=direction_hints,
        label_hints=label_hints,
    )

    all_metric_keys = sorted(set(base_metrics) | set(cand_metrics))
    metric_deltas: list[dict[str, Any]] = []
    net_delta_by_metric: dict[str, float | None] = {}
    for metric_key in all_metric_keys:
        b_meta = base_metrics.get(metric_key, {})
        c_meta = cand_metrics.get(metric_key, {})
        direction = (b_meta or c_meta).get("direction", "higher")
        label = b_meta.get("label") or c_meta.get("label") or metric_key
        b_score = _finite_float(b_meta.get("score"))
        c_score = _finite_float(c_meta.get("score"))
        delta = (
            round(c_score - b_score, 6)
            if b_score is not None and c_score is not None
            else None
        )
        status = _classify_signed_delta(
            delta, direction=direction, noise_threshold=threshold
        )
        metric_deltas.append(
            {
                "metric_key": metric_key,
                "label": str(label),
                "direction": direction,
                "baseline": b_score,
                "candidate": c_score,
                "delta": delta,
                "status": status,
            }
        )
        net_delta_by_metric[metric_key] = delta

    base_by_id = {row["example_id"]: row for row in base_rows}
    cand_by_id = {row["example_id"]: row for row in cand_rows}

    ordered_ids: list[str] = [row["example_id"] for row in base_rows]
    seen_ids = set(ordered_ids)
    for ex_id in sorted(cand_by_id):
        if ex_id not in seen_ids:
            ordered_ids.append(ex_id)

    row_diffs: list[dict[str, Any]] = []
    counts = {
        "regressed": 0,
        "improved": 0,
        "changed": 0,
        "unchanged": 0,
        "added": 0,
        "removed": 0,
    }

    for ex_id in ordered_ids:
        b_row = base_by_id.get(ex_id)
        c_row = cand_by_id.get(ex_id)

        if b_row is None and c_row is not None:
            counts["added"] += 1
            row_diffs.append(
                {
                    "example_id": ex_id,
                    "baseline_status": None,
                    "candidate_status": c_row["status"],
                    "baseline_scores": {},
                    "candidate_scores": deepcopy(c_row["scores"]),
                    "score_deltas": {},
                    "metric_statuses": {},
                    "delta": None,
                    "regression_status": "added",
                }
            )
            continue

        if c_row is None and b_row is not None:
            counts["removed"] += 1
            row_diffs.append(
                {
                    "example_id": ex_id,
                    "baseline_status": b_row["status"],
                    "candidate_status": None,
                    "baseline_scores": deepcopy(b_row["scores"]),
                    "candidate_scores": {},
                    "score_deltas": {},
                    "metric_statuses": {},
                    "delta": None,
                    "regression_status": "removed",
                }
            )
            continue

        assert b_row is not None and c_row is not None
        row_metric_keys = sorted(set(b_row["scores"]) | set(c_row["scores"]))
        score_deltas: dict[str, float | None] = {}
        metric_statuses: dict[str, str] = {}
        numeric_deltas: list[float] = []
        numeric_directions: set[str | None] = set()

        for metric_key in row_metric_keys:
            b_entry = b_row["scores"].get(metric_key, {})
            c_entry = c_row["scores"].get(metric_key, {})
            b_val = _finite_float(b_entry.get("value"))
            c_val = _finite_float(c_entry.get("value"))
            direction = direction_hints.get(
                metric_key,
                cand_metrics.get(metric_key, {}).get("direction", "higher"),
            )
            m_delta = (
                round(c_val - b_val, 6)
                if b_val is not None and c_val is not None
                else None
            )
            score_deltas[metric_key] = m_delta
            if m_delta is not None:
                numeric_deltas.append(m_delta)
                numeric_directions.add(direction)
                metric_statuses[metric_key] = _classify_signed_delta(
                    m_delta, direction=direction, noise_threshold=threshold
                )
            else:
                b_pass = b_entry.get("passed")
                c_pass = c_entry.get("passed")
                if b_pass is True and c_pass is False:
                    metric_statuses[metric_key] = "regressed"
                elif b_pass is False and c_pass is True:
                    metric_statuses[metric_key] = "improved"
                else:
                    metric_statuses[metric_key] = "within_noise"

        statuses = set(metric_statuses.values())
        if "regressed" in statuses:
            row_status = "regressed"
        elif "improved" in statuses:
            row_status = "improved"
        elif "changed" in statuses:
            row_status = "changed"
        else:
            row_status = "unchanged"
        counts[row_status] += 1

        # Never average raw deltas across heterogeneous metric directions
        # (e.g. higher-is-better accuracy + lower-is-better latency_ms).
        if len(numeric_directions) > 1:
            row_delta = None
        elif numeric_deltas:
            row_delta = round(sum(numeric_deltas) / len(numeric_deltas), 6)
        else:
            # No score on both sides: nothing was compared.
            row_delta = None
        row_diffs.append(
            {
                "example_id": ex_id,
                "baseline_status": b_row["status"],
                "candidate_status": c_row["status"],
                "baseline_scores": deepcopy(b_row["scores"]),
                "candidate_scores": deepcopy(c_row["scores"]),
                "score_deltas": score_deltas,
                "metric_statuses": metric_statuses,
                "delta": row_delta,
                "regression_status": row_status,
            }
        )

    summary = {
        "snapshot_id": snapshot.get("snapshot_id"),
        "snapshot_digest": snapshot.get("digest_sha256"),
        "noise_threshold": threshold,
        "total_rows": len(row_diffs),
        "regressed_count": counts["regressed"],
        "improved_count": counts["improved"],
        "changed_count": counts["changed"],
        "unchanged_count": counts["unchanged"],
        "added_count": counts["added"],
        "removed_count": counts["removed"],
        "net_delta_by_metric": net_delta_by_metric,
    }

    return {
        "snapshot_id": snapshot.get("snapshot_id"),
        "snapshot_label": snapshot.get("label"),
        "snapshot_digest": snapshot.get("digest_sha256"),
        "frozen": True,
        "summary": summary,
        "metric_deltas": metric_deltas,
        "row_diffs": row_diffs,
    }
