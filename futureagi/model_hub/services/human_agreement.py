"""Pair one evaluator's latest completed verdict with each item/label's human majority."""

from collections import defaultdict
from datetime import UTC, timedelta
from itertools import islice
from types import SimpleNamespace

from django.db.models import Q

from model_hub.models.annotation_queues import QueueItem
from model_hub.models.choices import QueueItemSourceType, QueueItemStatus, ScoreSource
from model_hub.models.score import Score
from model_hub.utils.agreement_metrics import AgreementCounts
from model_hub.utils.annotation_queue_evaluator import available_queue_evaluators
from model_hub.utils.annotation_queue_helpers import (
    _comparable_label_types,
    _majority_value,
    _matching_label_scale,
    _newest_ch_source_projects,
    _normalize_eval_output,
    _normalize_human_score_value,
)
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, EvalTargetType
from tracer.services.eval_result_provenance import EXECUTION_PROJECT_KEY

SLICE_DIMENSIONS = ("project", "queue", "label", "judge_verdict", "week")
_SPAN = QueueItemSourceType.OBSERVATION_SPAN.value
_TRACE = QueueItemSourceType.TRACE.value
_SOURCE_FIELDS = {_SPAN: "observation_span_id", _TRACE: "trace_id"}


def _latest_verdicts(config, items, output_type):
    verdicts = {}
    for source, target, fk in (
        (_SPAN, EvalTargetType.SPAN, "observation_span_id"),
        (_TRACE, EvalTargetType.TRACE, "trace_id"),
    ):
        ids = {item[fk] for item in items if item["source_type"] == source}
        if not ids:
            continue
        # Filter before selecting the latest row: an older in-project result
        # can still be valid. Historical rows without execution provenance are
        # ambiguous; a task's or evaluator's current project cannot repair them.
        rows = (
            EvalLogger.objects.filter(
                custom_eval_config_id=config.pk,
                target_type=target,
                deleted=False,
                status=EvalEntryStatus.COMPLETED,
                skipped_reason__isnull=True,
                error=False,
                **{
                    f"{fk}__in": ids,
                    f"output_metadata__{EXECUTION_PROJECT_KEY}": str(config.project_id),
                },
            )
            .order_by(fk, "-created_at", "-id")
            .distinct(fk)
            .values(
                fk,
                "created_at",
                "output_bool",
                "output_float",
                "output_str",
                "output_str_list",
            )
        )
        for row in rows:
            value = _normalize_eval_output(row, output_type)
            verdicts[source, row[fk]] = (
                value.casefold() if isinstance(value, str) else None,
                row["created_at"],
            )
    return verdicts


def _human_scores(config, items, label_id, output_type):
    workspace_id = config.project.workspace_id
    scores = Score.objects.filter(
        Q(workspace_id=workspace_id) | Q(workspace_id__isnull=True),
        queue_item_id__in=[item["id"] for item in items],
        organization_id=config.project.organization_id,
        deleted=False,
        label__organization_id=config.project.organization_id,
        label__workspace_id=workspace_id,
        label__deleted=False,
        score_source=ScoreSource.HUMAN.value,
    )
    if label_id is not None:
        scores = scores.filter(label_id=label_id)
    votes = defaultdict(lambda: defaultdict(list))
    labels = {}
    for row in scores.values(
        "queue_item_id",
        "label_id",
        "label__name",
        "label__type",
        "label__settings",
        "value",
    ):
        label = str(row["label_id"])
        votes[row["queue_item_id"]][label].append(row["value"])
        if label not in labels:
            labels[label] = {
                "label_name": row["label__name"],
                "label_type": row["label__type"],
                "comparable": row["label__type"] in _comparable_label_types(output_type)
                and _matching_label_scale(row["label__settings"], output_type, config),
            }
    return votes, labels


def _completed_items(config, queue):
    scope = Q(
        queue__custom_eval_config_id=config.pk,
        queue__deleted=False,
        queue__organization_id=config.project.organization_id,
        queue__workspace_id=config.project.workspace_id,
        organization_id=config.project.organization_id,
        deleted=False,
        status=QueueItemStatus.COMPLETED.value,
    )
    scope &= Q(workspace_id=config.project.workspace_id) | Q(workspace_id__isnull=True)
    scope &= Q(source_type=_SPAN, observation_span_id__isnull=False) | Q(
        source_type=_TRACE, trace_id__isnull=False
    )
    if queue is not None:
        scope &= Q(queue_id=queue.pk)
    return (
        QueueItem.objects.filter(scope)
        .order_by("pk")
        .values(
            "id",
            "queue_id",
            "project_id",
            "workspace_id",
            "source_type",
            "observation_span_id",
            "trace_id",
        )
    )


def _item_projects(config, items):
    """Resolve unstamped sources in the same scope as the annotator view."""
    projects = {}
    legacy = defaultdict(list)
    for item in items:
        if item["project_id"] is not None:
            projects[item["id"]] = str(item["project_id"])
        else:
            legacy[item["workspace_id"]].append(item)

    # Every item is already scoped to this organization and either this
    # workspace or NULL. Keep the NULL group separate, as the renderer does.
    for workspace_id, group in legacy.items():
        ids = defaultdict(set)
        for item in group:
            source = item["source_type"]
            ids[source].add(str(item[_SOURCE_FIELDS[source]]))
        spans, traces = _newest_ch_source_projects(
            ids[_SPAN],
            ids[_TRACE],
            item=SimpleNamespace(
                project_id=None,
                organization=config.project.organization,
                workspace=config.project.workspace if workspace_id else None,
            ),
            caller="human_agreement",
        )
        by_source = {_SPAN: spans, _TRACE: traces}
        for item in group:
            source = item["source_type"]
            # No CH copy (or unavailable CH) is unpaired. PG's soft FK can
            # point at a stale copy that the annotator never saw.
            projects[item["id"]] = by_source[source].get(
                str(item[_SOURCE_FIELDS[source]])
            )
    return projects


def _week_start(created):
    if created is None:
        return None
    day = created.astimezone(UTC).date()
    return (day - timedelta(days=day.weekday())).isoformat()


def _human_reference(info, values, judge, created, output_type):
    """Return one reference value or a single mutually exclusive exclusion."""
    if info is None:
        return None, "missing_human"
    if not info["comparable"]:
        return None, "incompatible_label"
    if judge is None:
        return None, "missing_judge" if created is None else "invalid_judge"
    majority = _majority_value(values)
    if majority is None:
        return None, "no_majority"
    human = _normalize_human_score_value(majority, info["label_type"], output_type)
    return (human.casefold(), None) if human is not None else (None, "invalid_human")


def _report(config, *, queue=None, since=None, slice_by=None, label_id=None):
    if slice_by is not None and slice_by not in SLICE_DIMENSIONS:
        raise ValueError(f"Unsupported agreement dimension: {slice_by}")
    output_type = config.eval_template.output_type_normalized
    if not output_type:
        return None
    overall = AgreementCounts()
    slices = defaultdict(AgreementCounts)
    label_stats = defaultdict(AgreementCounts)
    label_info = {}
    has_items = False
    project_id = str(config.project_id)
    items = _completed_items(config, queue).iterator(chunk_size=500)
    while batch := list(islice(items, 500)):
        has_items = True
        projects = _item_projects(config, batch)
        verdicts = _latest_verdicts(
            config,
            [item for item in batch if projects[item["id"]] == project_id],
            output_type,
        )
        votes, labels = _human_scores(config, batch, label_id, output_type)
        if queue is not None:
            label_info.update(labels)
        for item in batch:
            source = item["source_type"]
            project = projects[item["id"]]
            key = (source, item[_SOURCE_FIELDS[source]])
            judge, created = (
                verdicts.get(key, (None, None))
                if project == project_id
                else (None, None)
            )
            # Windows refer to the judge observation, not the queue creation
            # time. An undated/unjudged item cannot belong to a dated window.
            if since is not None and (created is None or created < since):
                continue
            dimensions = {
                "queue": str(item["queue_id"]),
                "project": project,
                "judge_verdict": judge,
                "week": _week_start(created),
            }
            for label, values in (votes.get(item["id"]) or {None: []}).items():
                if label is None and label_id is not None:
                    continue  # Optional label selection is a filter, not a remapping.
                human, reason = _human_reference(
                    labels.get(label), values, judge, created, output_type
                )
                if queue is not None and label is not None:
                    label_stats[label].add(judge, human, reason)
                overall.add(judge, human, reason)
                if slice_by:
                    dimensions["label"] = label
                    slices[dimensions[slice_by]].add(judge, human, reason)
    result = {
        **overall.report(),
        "slice_by": slice_by,
        "slices": [
            {"value": value, **counts.report()}
            for value, counts in sorted(
                slices.items(), key=lambda pair: (pair[0] is None, pair[0])
            )
        ],
    }
    if queue is not None:
        if not has_items:
            return None
        labels = {}
        for label, counts in label_stats.items():
            metrics = counts.report()
            accuracy = metrics["accuracy"]
            labels[label] = {
                **label_info[label],
                "total_comparisons": metrics["n"],
                "judge_human_agreement": round(accuracy, 3)
                if accuracy is not None
                else None,
            }
        accuracy = result["accuracy"]
        result.update(
            evaluator_name=config.name or config.eval_template.name or str(config.pk),
            labels=labels,
            overall_agreement=round(accuracy, 3) if accuracy is not None else None,
            total_comparisons=result["n"],
        )
    return result


def eval_human_agreement(
    config, *, organization_id, slice_by=None, since=None, label_id=None
):
    """Return metrics for all linked queues in the evaluator's current workspace."""
    current = (
        available_queue_evaluators(organization_id, config.project.workspace_id)
        .filter(pk=config.pk, project_id=config.project_id)
        .first()
    )
    return (
        _report(current, slice_by=slice_by, since=since, label_id=label_id)
        if current
        else None
    )


def queue_human_agreement(queue):
    """Queue-tab projection of exactly the same pairs used by the per-eval report."""
    if queue.custom_eval_config_id is None:
        return None
    from model_hub.utils.annotation_queue_evaluator import usable_queue_evaluator

    current = usable_queue_evaluator(queue)
    return _report(current, queue=queue) if current else None
