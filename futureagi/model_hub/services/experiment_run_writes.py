"""Validated writes for run plans, run items, and run lifecycle transitions."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, TypedDict
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.example_order import EXAMPLE_ORDER
from model_hub.services.run_metadata_public import (
    RESERVED_METADATA_KEYS,
)
from model_hub.services.run_metadata_public import (
    RUN_WRITE_METADATA_KEY as _RUN_KEY,
)
from tfc.routers import force_primary

_TERMINAL_ITEMS = frozenset({"completed", "failed", "skipped"})
_SCORE_STATUSES = frozenset(
    {"assessed", "unknown", "not_assessed", "unsupported", "error"}
)
_TRANSITIONS = {
    "draft": {"queued", "cancelled"},
    "queued": {"running", "cancelled"},
    "running": {"partial", "cancelled"},
    "partial": {"running", "cancelled"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
}


class RunWriteError(ValueError):
    """A run write failed validation, membership, lifecycle, or idempotency checks."""

    def __init__(self, *args, error_code=None, run_ids=()):
        super().__init__(*args)
        self.error_code = error_code
        self.run_ids = tuple(str(run_id) for run_id in run_ids if run_id)


# The longest evaluator text a score keeps (the external run API's own limit).
MAX_SCORE_EXPLANATION = 16384


def evaluator_reason(response: Any) -> str | None:
    """The text an evaluator gave for its verdict, as a score keeps it, or None.

    A receipt refuses NUL and lone surrogates; a paid score must not be lost for
    the wording of its reason.
    """
    if not isinstance(response, Mapping):
        return None
    text = response.get("reason") or response.get("explanation")
    if not isinstance(text, str) or not text.strip():
        return None
    clean = text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    return clean[:MAX_SCORE_EXPLANATION]


# The longest text of picked labels a score keeps.
MAX_SCORE_DISPLAY = 1000


def picked_labels(value: Any) -> dict[str, str]:
    """The labels an evaluator picked, as the ``display`` a score keeps, or {}.

    Several picks score as their mean, and two labels can share a score, so the
    number alone cannot name them.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    if not isinstance(value, Mapping):
        return {}
    picked = value.get("choices") or [value.get("choice")]
    if not isinstance(picked, list):
        return {}
    text = ", ".join(str(label) for label in picked if label not in (None, ""))
    # A receipt refuses NUL and lone surrogates, as for the reason above.
    clean = text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    return {"display": clean[:MAX_SCORE_DISPLAY]} if clean.strip() else {}


def _canonical(value: Any) -> str:
    def check(value: Any, active: set[int], depth: int = 0) -> Any:
        if depth > 100:
            raise RunWriteError("receipt payload is too deeply nested")
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            if "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
                raise RunWriteError("receipt payload contains an invalid JSON string")
            return value
        if isinstance(value, int):
            try:
                digits = len(str(abs(value)))
            except ValueError as exc:
                raise RunWriteError("receipt payload integer is too large") from exc
            if digits > 4300:
                raise RunWriteError("receipt payload integer is too large")
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise RunWriteError("receipt payload contains a non-finite number")
            return value
        if isinstance(value, list):
            identity = id(value)
            if identity in active:
                raise RunWriteError("receipt payload contains a cycle")
            active.add(identity)
            result = [check(item, active, depth + 1) for item in value]
            active.remove(identity)
            return result
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise RunWriteError("receipt payload object keys must be strings")
            identity = id(value)
            if identity in active:
                raise RunWriteError("receipt payload contains a cycle")
            active.add(identity)
            result = {
                check(key, active, depth + 1): check(item, active, depth + 1)
                for key, item in value.items()
            }
            active.remove(identity)
            return result
        raise RunWriteError("receipt payload contains a non-JSON value")

    return json.dumps(
        check(value, set()), sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _uuid(value: UUID | str) -> str:
    try:
        return str(value if isinstance(value, UUID) else UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise RunWriteError("identifier must be a valid UUID") from exc


class ExampleLookup(TypedDict):
    by_example_id: dict[str, str]
    by_legacy_row_id: dict[str, str]
    by_external_id: dict[str, str]
    ordered_example_ids: list[str]


def build_example_lookup(dataset_version_id: UUID | str) -> ExampleLookup:
    """Build a deterministic lookup of active examples within one dataset version."""
    rows = list(
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=UUID(_uuid(dataset_version_id)),
            deleted=False,
        )
        .select_related("legacy_row")
        .order_by(*EXAMPLE_ORDER)
        .values_list("example_id", "legacy_row_id", "external_id")
    )
    by_example_id: dict[str, str] = {}
    by_legacy_row_id: dict[str, str] = {}
    by_external_id: dict[str, str] = {}
    ordered_example_ids: list[str] = []
    for example_id, legacy_row_id, external_id in rows:
        canonical = str(example_id)
        by_example_id[canonical] = canonical
        ordered_example_ids.append(canonical)
        if legacy_row_id is not None:
            by_legacy_row_id[str(legacy_row_id)] = canonical
        if isinstance(external_id, str) and external_id.strip():
            by_external_id[external_id.strip()] = canonical
    return {
        "by_example_id": by_example_id,
        "by_legacy_row_id": by_legacy_row_id,
        "by_external_id": by_external_id,
        "ordered_example_ids": ordered_example_ids,
    }


def resolve_example_id(
    value: UUID | str | int | None,
    *,
    dataset_version_id: UUID | str | None = None,
    lookup: ExampleLookup | None = None,
) -> str:
    """Resolve a UUID, legacy row UUID, external_id, or 1-based row number to a canonical example UUID."""
    if isinstance(value, UUID):
        canonical = str(value)
        if lookup is not None and canonical not in lookup["by_example_id"]:
            return lookup["by_legacy_row_id"].get(canonical, canonical)
        return canonical
    if isinstance(value, bool) or value is None:
        raise RunWriteError(
            "identifier must be a valid UUID, external_id, or positive row number"
        )
    if isinstance(value, int):
        if value < 1:
            raise RunWriteError("numbered row identity must be a positive integer")
        token = str(value)
    elif isinstance(value, str):
        token = value.strip()
        if not token:
            raise RunWriteError(
                "identifier must be a non-empty UUID, external_id, or positive row number"
            )
        parsed_uuid: str | None
        try:
            parsed_uuid = str(UUID(token))
        except (TypeError, ValueError, AttributeError):
            parsed_uuid = None
        if parsed_uuid is not None:
            if lookup is not None and parsed_uuid not in lookup["by_example_id"]:
                return lookup["by_legacy_row_id"].get(parsed_uuid, parsed_uuid)
            return parsed_uuid
    else:
        raise RunWriteError("identifier must be a valid UUID")

    resolved_lookup = lookup
    if resolved_lookup is None and dataset_version_id is not None:
        resolved_lookup = build_example_lookup(dataset_version_id)
    if resolved_lookup is None:
        raise RunWriteError("identifier must be a valid UUID")

    if token in resolved_lookup["by_external_id"]:
        return resolved_lookup["by_external_id"][token]

    if token.isascii() and token.isdigit():
        index = int(token)
        if index >= 1 and str(index) == token:
            ordered = resolved_lookup["ordered_example_ids"]
            if 1 <= index <= len(ordered):
                return ordered[index - 1]
            raise RunWriteError(
                f"numbered row identity {token!r} is out of range for dataset version "
                f"({len(ordered)} items)"
            )

    raise RunWriteError(
        f"identifier {token!r} must be a valid UUID, external_id, or 1-based row number "
        "in this dataset version"
    )


def _receipt(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RunWriteError("receipt_key must be a non-empty string")
    return value.strip()


def _check_measures(**measures: float | None) -> None:
    for name, value in measures.items():
        try:
            valid = value is None or (
                not isinstance(value, bool)
                and math.isfinite(float(value))
                and value >= 0
            )
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            raise RunWriteError(f"{name} must be finite and non-negative")


def _metadata(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise RunWriteError("metadata must be a mapping")
    return dict(value)


def _envelope(value: Any) -> dict[str, Any]:
    metadata = _metadata(value)
    nested = metadata.get(_RUN_KEY, {})
    if not isinstance(nested, Mapping):
        raise RunWriteError(f"{_RUN_KEY} must be a mapping")
    metadata[_RUN_KEY] = dict(nested)
    return metadata


def _scope(
    organization_id: UUID | str, workspace_id: UUID | str | None
) -> dict[str, Any]:
    scope = {
        "dataset_version__dataset__organization_id": _uuid(organization_id),
        "dataset_version__dataset__deleted": False,
        "dataset_version__deleted": False,
        "deleted": False,
    }
    if workspace_id is not None:
        scope["dataset_version__dataset__workspace_id"] = _uuid(workspace_id)
    return scope


@contextmanager
def _run(
    run_id: UUID | str, organization_id: UUID | str, workspace_id: UUID | str | None
):
    with force_primary(), transaction.atomic():
        try:
            value = (
                ExperimentRun.no_workspace_objects.select_for_update(of=("self",))
                .select_related("dataset_version", "dataset_version__dataset")
                .filter(id=_uuid(run_id), **_scope(organization_id, workspace_id))
                .get()
            )
        except ExperimentRun.DoesNotExist as exc:
            raise RunWriteError("experiment run was not found in this tenant") from exc
        yield value


def _save_run(run: ExperimentRun, fields: Sequence[str]) -> ExperimentRun:
    run.full_clean()
    run.save(update_fields=[*fields, "updated_at"])
    if "completed_at" in fields and run.completed_at is not None:
        from model_hub.services.experiment_summary import schedule_run_summaries

        schedule_run_summaries(run)
    return run


def _identities(
    values: Iterable[tuple[UUID | str | int, int] | Mapping[str, Any]] | None,
    *,
    dataset_version_id: UUID | str | None = None,
) -> list[dict[str, Any]]:
    if values is None:
        raise RunWriteError("expected item identities")
    lookup = (
        build_example_lookup(dataset_version_id)
        if dataset_version_id is not None
        else None
    )
    result: dict[tuple[str, int], dict[str, Any]] = {}
    count = 0
    for value in values:
        count += 1
        if isinstance(value, Mapping):
            example_id = value.get("example_id", value.get("row_id"))
            trial = value.get("trial_number", 1)
        else:
            try:
                example_id, trial = value
            except (TypeError, ValueError) as exc:
                raise RunWriteError("expected item identities") from exc
        resolved_id = resolve_example_id(example_id, lookup=lookup)
        identity = (resolved_id, trial)
        if type(trial) is not int or trial < 1 or identity in result:
            raise RunWriteError(
                "item identities must have unique positive trial numbers"
            )
        result[identity] = {"example_id": identity[0], "trial_number": trial}
    if count != len(result):
        raise RunWriteError("item identities must be unique")
    return [result[key] for key in sorted(result)]


def _planned(run: ExperimentRun) -> set[tuple[str, int]]:
    plan = _envelope(run.metadata)[_RUN_KEY].get("plan")
    if not isinstance(plan, Mapping) or not isinstance(plan.get("identities"), list):
        raise RunWriteError("run plan must be pinned before execution")
    identities = _identities(plan["identities"])
    if not identities or plan.get("plan_hash") != _digest(identities):
        raise RunWriteError("run plan digest is invalid")
    return {(item["example_id"], item["trial_number"]) for item in identities}


def _score_refs(
    run: ExperimentRun, refs: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    if not isinstance(refs, (list, tuple)):
        raise RunWriteError("score_refs must be a list")
    allowed: set[str] = set()
    bindings: set[tuple[str, str]] = set()
    if not isinstance(run.evaluator_versions, list):
        raise RunWriteError("evaluator_versions must be a list")
    for version in run.evaluator_versions:
        if isinstance(version, str):
            allowed.add(_uuid(version))
        elif isinstance(version, Mapping):
            identifier = version.get(
                "evaluator_version_id", version.get("version_id", version.get("id"))
            )
            if identifier is None:
                raise RunWriteError("each evaluator version must identify a UUID")
            allowed.add(_uuid(identifier))
            if version.get("metric_id") is not None:
                bindings.add((_uuid(version["metric_id"]), _uuid(identifier)))
        else:
            raise RunWriteError("each evaluator version must identify a UUID")
    checked: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        if not isinstance(ref, Mapping):
            raise RunWriteError("each score reference must be a mapping")
        identifier = ref.get("evaluator_version_id", ref.get("version_id"))
        if identifier is None or _uuid(identifier) not in allowed:
            raise RunWriteError("score reference evaluator version is not pinned")
        if bindings:
            pair = (_uuid(ref.get("metric_id")), _uuid(identifier))
            if pair not in bindings:
                raise RunWriteError(
                    "score reference metric/evaluator pair is not pinned"
                )
            if pair in seen:
                raise RunWriteError("duplicate score reference metric/evaluator pair")
            seen.add(pair)
        value = ref.get("value", ref.get("score"))
        status = ref.get("status", "assessed" if value is not None else "not_assessed")
        if not isinstance(status, str) or status not in _SCORE_STATUSES:
            raise RunWriteError("score reference status is invalid")
        if status == "assessed":
            try:
                valid = (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                )
            except (TypeError, ValueError, OverflowError):
                valid = False
            if not valid:
                raise RunWriteError("assessed score reference must be finite numeric")
        checked.append(dict(ref))
    return checked


def pin_run_plan(
    *,
    run_id: UUID | str,
    organization_id: UUID | str,
    expected_items: Iterable[tuple[UUID | str | int, int] | Mapping[str, Any]],
    workspace_id: UUID | str | None = None,
) -> ExperimentRun:
    """Pin the exact active example/trial set required for finalization."""
    if expected_items is None:
        raise RunWriteError("expected item identities")
    with _run(run_id, organization_id, workspace_id) as run:
        plan_items = _identities(
            expected_items, dataset_version_id=run.dataset_version_id
        )
        if not plan_items:
            raise RunWriteError("run plan must contain at least one item")
        ids = [item["example_id"] for item in plan_items]
        available = {
            str(value)
            for value in DatasetVersionItem.no_workspace_objects.filter(
                dataset_version_id=run.dataset_version_id,
                example_id__in=ids,
                deleted=False,
            ).values_list("example_id", flat=True)
        }
        if set(ids) - available:
            raise RunWriteError(
                "run plan contains an example outside the dataset version"
            )
        metadata = _envelope(run.metadata)
        plan = {"identities": plan_items, "plan_hash": _digest(plan_items)}
        previous = metadata[_RUN_KEY].get("plan")
        if previous is not None:
            if previous == plan:
                return run
            raise RunWriteError("run plan is already pinned to a different item set")
        if run.status not in {"draft", "queued"}:
            raise RunWriteError("run plan can only be pinned before execution")
        metadata[_RUN_KEY]["plan"] = plan
        run.metadata = metadata
        return _save_run(run, ["metadata"])


def _claimed_item(
    run: ExperimentRun,
    membership: DatasetVersionItem,
    trial_number: int,
    claim_receipt: dict[str, Any],
) -> ExperimentRunItem:
    """An unsaved, running item of one dataset-version member."""
    metadata = _metadata(membership.metadata)
    for key in RESERVED_METADATA_KEYS:
        metadata.pop(key, None)
    metadata = _envelope(metadata)
    metadata[_RUN_KEY]["claim_receipt"] = claim_receipt
    return ExperimentRunItem(
        run=run,
        example_id=membership.example_id,
        trial_number=trial_number,
        status="running",
        input=membership.input,
        expected=membership.expected,
        metadata=metadata,
    )


def claim_run_item(
    *,
    run_id: UUID | str,
    example_id: UUID | str | int,
    trial_number: int = 1,
    receipt_key: str,
    organization_id: UUID | str,
    workspace_id: UUID | str | None = None,
    planned: set[tuple[str, int]] | None = None,
) -> ExperimentRunItem:
    """Claim one pinned item and make it running; same receipt is idempotent.

    ``planned``: the run's plan, from a caller that read it under this run's lock
    to write many items: reading it again for each one takes the square of them.
    """
    if type(trial_number) is not int or trial_number < 1:
        raise RunWriteError("trial_number must be a positive integer")
    receipt_key = _receipt(receipt_key)
    with _run(run_id, organization_id, workspace_id) as run:
        example_id = resolve_example_id(
            example_id, dataset_version_id=run.dataset_version_id
        )
        from model_hub.services.experiment_spend_cap import SpendCapReached
        from model_hub.services.experiment_submit import assert_run_within_spend_cap

        try:
            assert_run_within_spend_cap(run)
        except SpendCapReached as exc:
            raise RunWriteError(
                exc.message,
                error_code=exc.code,
                run_ids=(run.id,),
            ) from exc
        if run.status not in {"running", "partial"} or run.completed_at is not None:
            raise RunWriteError("run item can only be claimed while executing")
        if (example_id, trial_number) not in (planned or _planned(run)):
            raise RunWriteError("item identity is not in the pinned run plan")
        membership = DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=run.dataset_version_id,
            example_id=example_id,
            deleted=False,
        ).first()
        if membership is None:
            raise RunWriteError("example_id is not an active dataset-version member")
        item = (
            ExperimentRunItem.no_workspace_objects.select_for_update()
            .filter(
                run=run, example_id=example_id, trial_number=trial_number, deleted=False
            )
            .first()
        )
        if item is not None:
            claim = _envelope(item.metadata)[_RUN_KEY].get("claim_receipt")
            if isinstance(claim, Mapping) and claim.get("receipt_key") == receipt_key:
                return item
            raise RunWriteError("run item is already claimed")
        # The run lock also fences the connected runner's stop/resume endpoint.
        # Existing receipts remain readable; no new work starts after a stop.
        from model_hub.models.runners_connect import LocalRun

        if (
            run.task_kind == ExperimentRun.TaskKind.EXTERNAL
            and LocalRun.objects.filter(run_id=run.id, stopped=True).exists()
        ):
            raise RunWriteError("local run is stopped")
        item = _claimed_item(
            run, membership, trial_number, {"receipt_key": receipt_key}
        )
        item.full_clean()
        item.save()
        return item


_PROMPT_UNAVAILABLE = (
    "this evaluator needs the run's original prompt settings, "
    "which weren't recorded; re-run the experiment to score it "
    "with its current configuration"
)
_RESULT_FIELDS = (
    "status",
    "output",
    "error",
    "trace_id",
    "root_span_id",
    "latency_ms",
    "token_usage",
    "cost",
    "score_refs",
)
# Item envelope key: the metrics whose scores were added after the receipt.
LATER_SCORES_KEY = "later_score_metrics"


def checked_prompt_evidence(run, evidence):
    """Private JSON snapshot, never provider configuration or a live reference."""
    identity = run.metadata.get("native_identity", {})
    if (
        run.task_kind != "prompt"
        or not identity.get("native_config_hash")
        or not isinstance(evidence, dict)
        or set(evidence)
        != {"schema", "prompt_version_id", "native_config_hash", "messages"}
        or evidence["schema"] != "native_prompt_render/v1"
        or evidence["prompt_version_id"]
        != identity.get(
            "selected_producer_prompt_version_id", str(run.prompt_version_id)
        )
        or evidence["native_config_hash"]
        != identity.get(
            "selected_producer_config_hash", identity.get("native_config_hash")
        )
        or not isinstance(evidence["messages"], list)
        or any(
            not isinstance(m, dict)
            or not isinstance(m.get("role"), str)
            or "content" not in m
            for m in evidence["messages"]
        )
    ):
        raise RunWriteError(_PROMPT_UNAVAILABLE)
    try:
        return json.loads(_canonical(evidence))
    except RunWriteError as exc:
        raise RunWriteError(_PROMPT_UNAVAILABLE) from exc


def _terminal_payload(values, prompt_evidence=None, graph_evidence=None):
    payload = {key: values[key] for key in _RESULT_FIELDS}
    if prompt_evidence is not None or graph_evidence is not None:
        # FloatFields round-trip integers as floats. Legacy hashes stay unchanged.
        for key in ("latency_ms", "cost"):
            if payload[key] is not None:
                payload[key] = float(payload[key])
    if prompt_evidence is not None:
        payload["prompt_evidence"] = prompt_evidence
    if graph_evidence is not None:
        payload["graph_evidence"] = graph_evidence
    return payload


def later_score_metrics(item) -> set[str]:
    """Metrics scored on this item after its receipt was sealed."""
    metadata = item.metadata if isinstance(item.metadata, Mapping) else {}
    envelope = metadata.get(_RUN_KEY)
    later = envelope.get(LATER_SCORES_KEY) if isinstance(envelope, Mapping) else None
    return {str(value) for value in later} if isinstance(later, list) else set()


def sealed_result(item) -> dict[str, Any]:
    """The item's result as its receipt sealed it.

    An evaluation added after the run finished appends its score without
    touching the receipt, so every receipt check reads the result from here.
    """
    values = {key: getattr(item, key) for key in _RESULT_FIELDS}
    later = later_score_metrics(item)
    if later and isinstance(values["score_refs"], list):
        values["score_refs"] = [
            ref
            for ref in values["score_refs"]
            if not isinstance(ref, Mapping) or str(ref.get("metric_id")) not in later
        ]
    return values


def verified_prompt_evidence(item):
    receipt = (item.metadata or {}).get(_RUN_KEY, {}).get("result_receipt", {})
    if "prompt_evidence" not in receipt:
        return None
    evidence = checked_prompt_evidence(item.run, receipt["prompt_evidence"])
    payload = _terminal_payload(sealed_result(item), evidence)
    if _digest(payload) != receipt.get("payload_hash"):
        raise RunWriteError(_PROMPT_UNAVAILABLE)
    return evidence


def record_run_item_result(
    *,
    item_id: UUID | str,
    status: Literal["completed", "failed", "skipped"],
    receipt_key: str,
    organization_id: UUID | str,
    output: Any = None,
    error: Any = None,
    trace_id: str | None = None,
    root_span_id: str | None = None,
    latency_ms: float | None = None,
    token_usage: Any = None,
    cost: float | None = None,
    score_refs: Sequence[Mapping[str, Any]] = (),
    workspace_id: UUID | str | None = None,
    prompt_evidence=None,
    graph_evidence=None,
    planned: set[tuple[str, int]] | None = None,
) -> ExperimentRunItem:
    """Write a terminal result; identical receipt and payload retries are no-ops.

    ``planned``: as in claim_run_item.
    """
    if not isinstance(status, str) or status not in _TERMINAL_ITEMS:
        raise RunWriteError("result status must be completed, failed, or skipped")
    if status == "completed" and error is not None:
        raise RunWriteError("completed result cannot contain an error")
    receipt_key = _receipt(receipt_key)
    _check_measures(latency_ms=latency_ms, cost=cost)
    with force_primary(), transaction.atomic():
        try:
            run = (
                ExperimentRun.no_workspace_objects.select_for_update(of=("self",))
                .select_related("dataset_version", "dataset_version__dataset")
                .filter(
                    **_scope(organization_id, workspace_id),
                    items__id=_uuid(item_id),
                    items__deleted=False,
                )
                .get()
            )
            item = ExperimentRunItem.no_workspace_objects.select_for_update().get(
                id=_uuid(item_id), run=run, deleted=False
            )
        except (ExperimentRun.DoesNotExist, ExperimentRunItem.DoesNotExist) as exc:
            raise RunWriteError("run item was not found in this tenant") from exc
        if (str(item.example_id), item.trial_number) not in (planned or _planned(run)):
            raise RunWriteError("item identity is not in the pinned run plan")
        if not DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=run.dataset_version_id, example_id=item.example_id
        ).exists():
            raise RunWriteError("example_id is not an active dataset-version member")
        checked = _score_refs(run, score_refs)
        payload = {
            "status": status,
            "output": output,
            "error": error,
            "trace_id": trace_id,
            "root_span_id": root_span_id,
            "latency_ms": latency_ms,
            "token_usage": token_usage,
            "cost": cost,
            "score_refs": checked,
        }
        prompt_evidence = (
            checked_prompt_evidence(run, prompt_evidence)
            if prompt_evidence is not None
            else None
        )
        if graph_evidence is not None:
            from model_hub.services.stored_graph_evaluations import (
                carried_graph_evidence,
            )

            if graph_evidence != carried_graph_evidence(
                item,
                graph_evidence.get("outputs"),
            ):
                raise RunWriteError("Stored graph evidence changed on replay")
        payload = _terminal_payload(payload, prompt_evidence, graph_evidence)
        payload_hash = _digest(payload)
        metadata = _envelope(item.metadata)
        previous = metadata[_RUN_KEY].get("result_receipt")
        if item.status in _TERMINAL_ITEMS:
            if (
                isinstance(previous, Mapping)
                and previous.get("receipt_key") == receipt_key
                and previous.get("payload_hash") == payload_hash
            ):
                return item
            raise RunWriteError("terminal run item cannot be overwritten")
        # A stopped run keeps the results of rows already claimed (their call
        # was sent before the stop, and paid for): they are saved and counted
        # even when they arrive after the run was ended. No new row can be
        # claimed on it (claim_run_item), and other ended runs stay closed.
        if run.status != "cancelled" and (
            run.completed_at is not None or run.status not in {"running", "partial"}
        ):
            raise RunWriteError(
                "cannot write a new result after the run is terminal or inactive"
            )
        if not DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=run.dataset_version_id,
            example_id=item.example_id,
            deleted=False,
        ).exists():
            raise RunWriteError(
                "example_id is no longer an active dataset-version member"
            )
        metadata[_RUN_KEY]["result_receipt"] = {
            "receipt_key": receipt_key,
            "payload_hash": payload_hash,
            **(
                {"graph_evidence": graph_evidence} if graph_evidence is not None else {}
            ),
            **(
                {"prompt_evidence": prompt_evidence}
                if prompt_evidence is not None
                else {}
            ),
        }
        item.status, item.output, item.error = status, output, error
        item.trace_id, item.root_span_id = trace_id, root_span_id
        item.latency_ms, item.token_usage, item.cost = latency_ms, token_usage, cost
        item.score_refs, item.metadata = checked, metadata
        item.full_clean()
        item.save(
            update_fields=[
                "status",
                "output",
                "error",
                "trace_id",
                "root_span_id",
                "latency_ms",
                "token_usage",
                "cost",
                "score_refs",
                "metadata",
                "updated_at",
            ]
        )
        if cost is not None:
            from model_hub.services.experiment_submit import enforce_run_spend_cap

            enforce_run_spend_cap(run)
        return item


@dataclass(frozen=True)
class CarriedResult:
    """A completed result of an earlier run, for one row of a new one."""

    example_id: str
    receipt_key: str
    output: Any
    trace_id: str | None
    root_span_id: str | None
    latency_ms: float | None
    token_usage: Any
    cost: float | None
    score_refs: Sequence[Mapping[str, Any]]
    #: Kept beside the row's own metadata: where the result comes from.
    metadata: Mapping[str, Any]


def record_carried_results(
    *,
    run_id: UUID | str,
    organization_id: UUID | str,
    workspace_id: UUID | str | None = None,
    results: Sequence[CarriedResult],
) -> list[ExperimentRunItem]:
    """Write earlier results into a run that is being admitted; all or nothing.

    The rules of claim_run_item and record_run_item_result, for many rows at once:
    a run can keep thousands, and one lock, one read of its plan and one of the
    version's rows serve them all. Nothing here was paid for by this run, so its
    spend cap is not asked.
    """
    with _run(run_id, organization_id, workspace_id) as run:
        if run.completed_at is not None or run.status not in {"draft", "queued"}:
            raise RunWriteError("results can only be carried before the run executes")
        ids = [_uuid(result.example_id) for result in results]
        if len(set(ids)) != len(ids) or {(value, 1) for value in ids} - _planned(run):
            raise RunWriteError("item identity is not in the pinned run plan")
        members = {
            str(member.example_id): member
            for member in DatasetVersionItem.no_workspace_objects.filter(
                dataset_version_id=run.dataset_version_id,
                example_id__in=ids,
                deleted=False,
            )
        }
        if len(members) != len(ids):
            raise RunWriteError("example_id is not an active dataset-version member")
        if ExperimentRunItem.no_workspace_objects.filter(
            run=run, example_id__in=ids, trial_number=1
        ).exists():
            raise RunWriteError("run item is already claimed")
        items = []
        for example_id, result in zip(ids, results, strict=True):
            receipt_key = _receipt(result.receipt_key)
            _check_measures(latency_ms=result.latency_ms, cost=result.cost)
            item = _claimed_item(
                run,
                members[example_id],
                1,
                {"receipt_key": receipt_key, "kind": "carried"},
            )
            item.status, item.output = "completed", result.output
            item.trace_id, item.root_span_id = result.trace_id, result.root_span_id
            item.latency_ms, item.cost = result.latency_ms, result.cost
            item.token_usage = result.token_usage
            item.score_refs = _score_refs(run, result.score_refs)
            payload = {name: getattr(item, name) for name in _RESULT_FIELDS}
            item.metadata[_RUN_KEY]["result_receipt"] = {
                "receipt_key": receipt_key,
                "payload_hash": _digest(payload),
            }
            item.metadata.update(result.metadata)
            # The run and its unique rows were checked above, once for all.
            item.full_clean(
                exclude={"run"}, validate_unique=False, validate_constraints=False
            )
            items.append(item)
        return ExperimentRunItem.no_workspace_objects.bulk_create(items, batch_size=500)


def transition_run(
    *,
    run_id: UUID | str,
    status: str,
    organization_id: UUID | str,
    workspace_id: UUID | str | None = None,
    now: datetime | None = None,
) -> ExperimentRun:
    """Apply draft/queue/running/partial/cancelled transitions under a lock."""
    if not isinstance(status, str) or status not in _TRANSITIONS:
        raise RunWriteError(f"unknown run status: {status}")
    with _run(run_id, organization_id, workspace_id) as run:
        if run.status == status:
            return run
        if run.completed_at is not None:
            raise RunWriteError("sealed run cannot transition")
        if status not in _TRANSITIONS[run.status]:
            raise RunWriteError(f"cannot transition run from {run.status} to {status}")
        if status in {"queued", "running"}:
            _planned(run)
        timestamp = now or timezone.now()
        fields = ["status"]
        run.status = status
        if status == "running" and run.started_at is None:
            run.started_at, fields = timestamp, ["status", "started_at"]
        if status == "cancelled":
            run.completed_at, fields = timestamp, [*fields, "completed_at"]
        return _save_run(run, fields)


def finalize_run(
    *,
    run_id: UUID | str,
    organization_id: UUID | str,
    workspace_id: UUID | str | None = None,
    now: datetime | None = None,
) -> ExperimentRun:
    """Derive completed/partial/failed only from the pinned, terminal item set."""
    with _run(run_id, organization_id, workspace_id) as run:
        if run.status == "cancelled":
            raise RunWriteError("cancelled run cannot be finalized")
        expected = _planned(run)
        items = list(
            ExperimentRunItem.no_workspace_objects.select_for_update().filter(
                run=run, deleted=False
            )
        )
        actual = {(str(item.example_id), item.trial_number): item for item in items}
        if expected != actual.keys():
            raise RunWriteError("run item set does not match pinned plan")
        if any(item.status not in _TERMINAL_ITEMS for item in items):
            raise RunWriteError("run has pending or running items")
        statuses = {item.status for item in items}
        target = (
            "completed"
            if statuses == {"completed"}
            else "partial"
            if "completed" in statuses
            else "failed"
        )
        if run.completed_at is not None:
            if run.status == target:
                return run
            raise RunWriteError("sealed run result no longer matches its items")
        if run.status not in {"running", "partial"}:
            raise RunWriteError(f"cannot finalize run from {run.status}")
        run.status, run.completed_at = target, now or timezone.now()
        return _save_run(run, ["status", "completed_at"])


def dataset_version_comparison_key(run: ExperimentRun) -> str:
    """Canonical dataset snapshot identity for comparing runs across uploads.

    Successive explicit-items SDK uploads of identical rows create distinct
    DatasetVersion rows with identical example_ids and identical non-empty
    content_hash. Those versions share one comparison key so runs across them
    compare cleanly, while distinct content hashes or legacy empty-hash
    versions stay keyed by dataset_version_id.
    """
    version = getattr(run, "dataset_version", None)
    content_hash = (getattr(version, "content_hash", None) or "").strip()
    dataset_id = getattr(version, "dataset_id", None)
    if content_hash and dataset_id is not None:
        return f"content:{dataset_id}:{content_hash}"
    return f"version:{run.dataset_version_id}"


def same_dataset_snapshot(left: ExperimentRun, right: ExperimentRun) -> bool:
    """Return True when two runs target the same immutable dataset snapshot."""
    if left.dataset_version_id == right.dataset_version_id:
        return True
    return dataset_version_comparison_key(left) == dataset_version_comparison_key(right)
