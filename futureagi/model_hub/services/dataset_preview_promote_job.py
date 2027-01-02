"""Score the rows of a promoted run outside the request.

One pass scores rows in parallel for a limited time and then queues the next one.
A row is claimed before its evaluator is called and belongs to the pass that
claimed it, so no row is ever sent, or charged, twice.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from datetime import timedelta
from threading import Event, Lock
from typing import Any

import structlog
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from accounts.models.user import User
from model_hub.models.choices import ModelChoices, OwnerChoices
from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.agent_engine_groups import (
    engine_group,
    settings_of_children,
    settle_group_inside,
)
from model_hub.services.dataset_preview_promote import (
    FAILED_COLUMNS,
    FAILED_RESULTS,
    RUN_SOURCE,
    PreviewPromoteEvaluationRunner,
    _resolve_mapped_value,
    _row_context,
    default_row_inputs,
    storable_text,
)
from model_hub.services.experiment_run_writes import (
    _RUN_KEY,
    RunWriteError,
    _envelope,
    claim_run_item,
    finalize_run,
    record_run_item_result,
    transition_run,
)
from model_hub.utils.composite_execution import (
    execute_composite_children_sync,
    incomplete_composite_reason,
)
from tfc.routers import force_primary
from tfc.telemetry import wrap_for_thread
from tfc.utils.error_codes import get_error_message

logger = structlog.get_logger(__name__)

WORKERS = 5
# One activity may run for an hour: score, then wait for rows a lost pass claimed.
SCORING_SECONDS = 1500
PASS_SECONDS = 3300
POLL_SECONDS = 15
# No evaluator call lasts this long: whoever claimed the row is gone.
INTERRUPTED_AFTER = timedelta(minutes=30)
INTERRUPTED = "Scoring this row was interrupted, so its result is unknown."
_MAX_ERROR_CHARS = 500


def dispatch(run_id, *, own_id: bool = False) -> None:
    """Queue a pass. A second request for a new run joins the queued one.

    ``own_id`` starts another pass beside whatever still holds the run's id: the
    pass that queues it, or one that stopped working. Row claims keep them apart.
    """
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from model_hub.tasks.dataset_preview_promote import score_promoted_run

    task_id = f"preview-promotion-{run_id}"
    if own_id:
        task_id = f"{task_id}-{uuid.uuid4().hex[:8]}"
    try:
        score_promoted_run.apply_async(
            args=(str(run_id),), task_id=task_id, dispatch_timeout_seconds=10
        )
    except WorkflowAlreadyStartedError:
        pass


class CompositeRowEvaluator:
    """Score one row with the composite as its pinned version saved it."""

    def __init__(self, *, dataset, template, version, metric, mapping, pair) -> None:
        self._dataset = dataset
        self._template = template
        self._version = version
        self._metric = metric
        self._mapping = mapping
        self._pair = pair

    def _definition(self) -> tuple[EvalTemplate, list[CompositeEvalChild]]:
        snapshot = self._version.config_snapshot or {}
        if "children" not in snapshot:
            # Saved before a version held its children: the live ones ran with it.
            return self._template, list(
                CompositeEvalChild.objects.filter(parent=self._template, deleted=False)
                .select_related("child", "pinned_version")
                .order_by("order")
            )
        parent = copy(self._template)
        parent.config = {
            **deepcopy(self._template.config or {}),
            "jury": deepcopy(snapshot.get("jury")),
        }
        for name in (
            "aggregation_enabled",
            "aggregation_function",
            "composite_child_axis",
        ):
            if name in snapshot:
                setattr(parent, name, snapshot[name])
        parent.pass_threshold = self._version.pass_threshold
        # As the composite itself: of this workspace, or from before workspaces.
        own = Q(workspace__isnull=True) | Q(workspace_id=self._dataset.workspace_id)
        links = []
        for saved in snapshot["children"]:
            child = EvalTemplate.no_workspace_objects.filter(
                Q(owner=OwnerChoices.SYSTEM.value)
                | (Q(organization_id=self._dataset.organization_id) & own),
                pk=saved["child_id"],
                deleted=False,
            ).first()
            if child is None:
                raise RunWriteError(
                    f"{saved.get('child_name') or 'An evaluator'} of this composite "
                    "is no longer available."
                )
            pin = None
            if saved.get("pinned_version_id"):
                pin = EvalTemplateVersion.objects.filter(
                    pk=saved["pinned_version_id"], eval_template=child
                ).first()
            links.append(
                CompositeEvalChild(
                    parent=parent,
                    child=child,
                    order=saved["order"],
                    weight=saved["weight"],
                    config=deepcopy(saved.get("config") or {}),
                    pinned_version=pin,
                )
            )
        return parent, sorted(links, key=lambda link: link.order)

    def _inputs(self, item: DatasetVersionItem) -> dict[str, Any]:
        if self._mapping:
            return {
                key: _resolve_mapped_value(item.input, reference)
                for key, reference in self._mapping.items()
            }
        return default_row_inputs(item) if isinstance(item.input, Mapping) else {}

    def evaluate_item(
        self, item: DatasetVersionItem
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        parent, links = self._definition()
        mapping = self._inputs(item)
        if (parent.config or {}).get("jury"):
            from model_hub.services.jury_dataset_reports import decode_jury_mapping

            mapping = decode_jury_mapping(mapping)
        # Only the pinned version's settings and weights: the dataset evaluation may
        # have been edited since the run was made.
        with engine_group("eval_column", self._metric.id):
            settle_group_inside(
                self._dataset.organization_id, settings_of_children(links)
            )
            outcome = execute_composite_children_sync(
                parent=parent,
                child_links=links,
                mapping=mapping,
                config={},
                org=self._dataset.organization,
                workspace=self._dataset.workspace,
                model=self._metric.model or ModelChoices.TURING_LARGE.value,
                source="composite_eval_dataset",
                row_source=lambda *, is_mapped: _row_context(item),
            )
        summary = storable_text(outcome.summary or "")[:16384]
        if outcome.aggregate_score is None:
            reasons = [child.error for child in outcome.child_results if child.error]
            message = reasons[0] if reasons else "No evaluator returned a score."
            return {
                **self._pair,
                "status": "error",
                "explanation": storable_text(message),
            }, {}
        incomplete = incomplete_composite_reason(parent, outcome)
        if incomplete is not None:
            return {
                **self._pair,
                "status": "error",
                "explanation": storable_text(incomplete)[:16384],
            }, {}
        ref = {
            **self._pair,
            "status": "assessed",
            "value": float(outcome.aggregate_score),
            **({"explanation": summary} if summary else {}),
        }
        return ref, {
            "status": "assessed",
            "value": ref["value"],
            "explanation": summary or None,
        }


def _open_run(run_id) -> ExperimentRun | None:
    """The run while it still takes results."""
    run = (
        ExperimentRun.no_workspace_objects.select_related(
            "dataset_version__dataset__organization",
            "dataset_version__dataset__workspace",
        )
        .filter(
            pk=run_id,
            deleted=False,
            completed_at__isnull=True,
            status__in=["queued", "running", "partial"],
            dataset_version__deleted=False,
            dataset_version__dataset__deleted=False,
        )
        .first()
    )
    if run is None or _envelope(run.metadata).get("source") != RUN_SOURCE:
        return None
    return run


def _evaluator_of(run: ExperimentRun) -> Callable[[], Any] | None:
    """Builds one evaluator per row, as a runner keeps its row's state. None when
    the person or the evaluator of the run is gone."""
    dataset = run.dataset_version.dataset
    metadata = _envelope(run.metadata)
    (pin,) = run.evaluator_versions
    creator = User.objects.filter(  # type: ignore[misc]  # no recorded creator: nobody
        pk=(metadata[_RUN_KEY].get("creation") or {}).get("created_by_id"),
        is_active=True,
    ).first()
    template = EvalTemplate.no_workspace_objects.filter(
        pk=pin["template_id"], deleted=False
    ).first()
    version = EvalTemplateVersion.objects.filter(
        pk=pin["evaluator_version_id"], deleted=False
    ).first()
    metric = UserEvalMetric.no_workspace_objects.filter(
        pk=pin["metric_id"], deleted=False
    ).first()
    if (
        creator is None
        or template is None
        or version is None
        or metric is None
        or not creator.can_access_organization(dataset.organization)
        or (dataset.workspace and not creator.can_write_to_workspace(dataset.workspace))
    ):
        return None
    mapping = metadata.get("column_mapping") or {}
    if template.template_type == "composite":
        return lambda: CompositeRowEvaluator(
            dataset=dataset,
            template=template,
            version=version,
            metric=metric,
            mapping=mapping,
            pair=_pair(run),
        )
    return lambda: PreviewPromoteEvaluationRunner(
        run=run,
        dataset=dataset,
        template=template,
        eval_version=version,
        metric=metric,
        mapping=mapping,
        actor_user_id=str(creator.id),
    )


def _pair(run: ExperimentRun) -> dict[str, str]:
    (pin,) = run.evaluator_versions
    return {
        "metric_id": str(pin["metric_id"]),
        "evaluator_version_id": str(pin["evaluator_version_id"]),
    }


def _scope(run: ExperimentRun) -> dict[str, Any]:
    dataset = run.dataset_version.dataset
    return {
        "organization_id": dataset.organization_id,
        "workspace_id": dataset.workspace_id,
    }


def _items(run: ExperimentRun):
    return ExperimentRunItem.no_workspace_objects.filter(run=run, deleted=False)


def _unclaimed(run: ExperimentRun) -> list[uuid.UUID]:
    plan = _envelope(run.metadata)[_RUN_KEY]["plan"]["identities"]
    claimed = {str(pk) for pk in _items(run).values_list("example_id", flat=True)}
    planned = {row["example_id"] for row in plan} - claimed
    return [
        pk
        for pk, example_id in DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id=run.dataset_version_id, deleted=False
        )
        .order_by("created_at", "id")
        .values_list("pk", "example_id")
        if str(example_id) in planned
    ]


def _record(run, claimed, receipt, ref, output=None) -> None:
    failed = ref["status"] == "error"
    message = ref.get("explanation") or "Evaluator returned an error."
    try:
        record_run_item_result(
            item_id=claimed.id,
            status="failed" if failed else "completed",
            receipt_key=receipt,
            output=None if failed else output,
            error={"message": message[:_MAX_ERROR_CHARS]} if failed else None,
            score_refs=[ref],
            **_scope(run),
        )
    except RunWriteError:
        # The row was already closed, or its version was deleted meanwhile.
        logger.warning(
            "promoted_run_result_refused", run_id=str(run.id), item_id=str(claimed.id)
        )


def _refuse_failed_inputs(run, item) -> None:
    """As a dataset evaluation: a row whose input is a failed cell is not judged."""
    metadata = item.metadata or {}
    inputs = metadata.get(FAILED_COLUMNS) or []
    failed = [*inputs, *(metadata.get(FAILED_RESULTS) or [])]
    if not failed:
        return
    # Without a mapping the evaluator reads the whole row, but the failed result of
    # another evaluation is not its input. A reference is a column, or a path into
    # one, as _resolve_mapped_value reads it.
    mapping = _envelope(run.metadata).get("column_mapping") or {}
    if (inputs and not mapping) or any(
        reference in failed
        or (
            reference not in item.input
            and re.split(r"[.\[]", reference, maxsplit=1)[0] in failed
        )
        for reference in mapping.values()
    ):
        raise ValueError(get_error_message("EVALUATION_NOT_FOR_ERROR_CELL"))


def _score_row(run, item_pk, build, token) -> bool:
    """Score one row. False when the run takes no more rows."""
    item = DatasetVersionItem.no_workspace_objects.get(pk=item_pk)
    receipt = f"preview-promote:{run.id}:{item.example_id}:{token}"
    try:
        claimed = claim_run_item(
            run_id=run.id,
            example_id=item.example_id,
            trial_number=1,
            receipt_key=receipt,
            **_scope(run),
        )
    except RunWriteError:
        # Another pass has the row, or the run was stopped.
        return _open_run(run.id) is not None
    try:
        _refuse_failed_inputs(run, item)
        ref, output = build().evaluate_item(item)
    except Exception as exc:  # noqa: BLE001 - one row's failure is that row's result
        logger.warning(
            "promoted_run_row_failed",
            run_id=str(run.id),
            item_id=str(claimed.id),
            error_type=type(exc).__name__,
        )
        ref = {**_pair(run), "status": "error", "explanation": storable_text(str(exc))}
        output = {}
    _record(run, claimed, receipt, ref, output)
    return True


def _score_rows(run, build) -> None:
    deadline = time.monotonic() + SCORING_SECONDS
    token = uuid.uuid4().hex
    rows = iter(_unclaimed(run))
    lock, stop = Lock(), Event()

    def work() -> None:
        close_old_connections()
        try:
            with force_primary():
                while not stop.is_set() and time.monotonic() < deadline:
                    with lock:
                        item_pk = next(rows, None)
                    if item_pk is None:
                        return
                    if not _score_row(run, item_pk, build, token):
                        stop.set()
        except Exception:
            stop.set()
            raise
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        futures = [executor.submit(wrap_for_thread(work)) for _ in range(WORKERS)]
    for future in futures:
        future.result()


def _close_interrupted(run, until: float) -> bool:
    """Fail the rows a lost pass had claimed. False while one may still finish."""
    while True:
        running = _items(run).filter(status="running")
        for item in running.filter(updated_at__lt=timezone.now() - INTERRUPTED_AFTER):
            ref = {**_pair(run), "status": "error", "explanation": INTERRUPTED}
            _record(run, item, f"preview-promote:{run.id}:interrupted", ref)
        if not running.exists():
            return True
        if time.monotonic() >= until:
            return False
        time.sleep(POLL_SECONDS)


@force_primary()
def run_preview_promotion(run_id) -> str:
    """One pass over a promoted run; returns the state it leaves the run in."""
    started = time.monotonic()
    run = _open_run(run_id)
    if run is None:
        return "ended"
    build = _evaluator_of(run)
    if build is None:
        transition_run(run_id=run.id, status="cancelled", **_scope(run))
        return "cancelled"
    if run.status == "queued":
        transition_run(run_id=run.id, status="running", **_scope(run))
    before = len(_unclaimed(run))
    _score_rows(run, build)
    if _open_run(run_id) is None:
        return "ended"
    left = len(_unclaimed(run))
    if left:
        if left == before:
            # Retried by the queue, then shown as stopped: never an endless loop.
            raise RuntimeError("No row of the promoted run could be claimed.")
        dispatch(run.id, own_id=True)
        return "continued"
    if not _close_interrupted(run, started + PASS_SECONDS):
        dispatch(run.id, own_id=True)
        return "continued"
    return str(finalize_run(run_id=run.id, **_scope(run)).status)
