"""Persistent actor flags, shared notes and run-set verdicts."""

import json
from uuid import uuid4

from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.task_review import TaskReview
from model_hub.services.results_catalog import (
    ResultsReadError,
    bounded_list,
    checked_runs,
    scoped_dataset,
)


def review_scope(request, dataset_id, row_id, ids):
    dataset = scoped_dataset(request, dataset_id)
    from model_hub.services.task_legacy import is_legacy, legacy_experiment
    from model_hub.services.task_sessions import session_source

    checked_runs(
        dataset,
        [rid for rid in ids if not rid.startswith("session:") and not is_legacy(rid)],
    )
    for rid in ids:
        if rid.startswith("session:"):
            session_source(request, dataset, row_id, rid)
        elif is_legacy(rid):
            legacy_experiment(dataset, rid)
    examples = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version__dataset=dataset,
        dataset_version__deleted=False,
        dataset_version__organization_id=dataset.organization_id,
        dataset_version__workspace_id=dataset.workspace_id,
        deleted=False,
    )
    if not examples.filter(example_id=row_id).exists():
        raise ResultsReadError("Row not found", 404)
    return dataset, examples.values("example_id").distinct().count()


def review_row_id(request, dataset_id, row_id):
    """The row a review link names, as its example id."""
    from model_hub.services.task_legacy import example_row_id

    return example_row_id(scoped_dataset(request, dataset_id), str(row_id))


def public(records, actor, can_write):
    return [
        {
            **{k: v for k, v in rec.items() if k != "actor_id"},
            "mine": rec["actor_id"] == actor,
            "can_delete": can_write and rec["actor_id"] == actor,
        }
        for rec in records
    ]


def review_state(dataset, row_id, ids, user, total, workspace):
    actor = str(user.id)
    can_write = bool(workspace and user.can_write_to_workspace(workspace))
    rows, current = {}, {}
    visible = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version__dataset=dataset,
        dataset_version__deleted=False,
        dataset_version__organization_id=dataset.organization_id,
        dataset_version__workspace_id=dataset.workspace_id,
        deleted=False,
    ).values("example_id")
    records = TaskReview.objects.filter(dataset=dataset, row_id__in=visible)
    for record in bounded_list(records, ("state",)):
        state = record.state
        mine = state.get("actors", {}).get(actor, {})
        verdicts = [
            v
            for pair in state.get("pairs", {}).values()
            for v in pair
            if v["actor_id"] == actor
        ]
        verdicts.sort(key=lambda v: v["at"])
        rows[str(record.row_id)] = {
            "viewed": mine.get("viewed", False),
            "flagged": mine.get("flagged", False),
            "verdicts": len(verdicts),
            "notes": len(state.get("notes", [])),
            "last_choice": verdicts[-1]["choice"] if verdicts else None,
        }
        if str(record.row_id) == str(row_id):
            current = state
    mine = current.get("actors", {}).get(actor, {})
    return {
        "viewed": mine.get("viewed", False),
        "flagged": mine.get("flagged", False),
        "verdicts": public(
            current.get("pairs", {}).get(",".join(sorted(ids)), []),
            actor,
            can_write,
        ),
        "notes": public(current.get("notes", []), actor, can_write),
        "rows": rows,
        "progress": {
            "total": total,
            "reviewed": sum(
                bool(row["viewed"] or row["verdicts"]) for row in rows.values()
            ),
        },
    }


def write_review(dataset, data, user):
    # Caller holds the dataset row lock, including during first-row creation.
    record, _ = TaskReview.objects.get_or_create(
        dataset=dataset,
        row_id=data["row_id"],
    )
    state = record.state
    actor = str(user.id)
    mine = state.setdefault("actors", {}).setdefault(actor, {})
    for flag in ("viewed", "flagged"):
        if flag in data:
            mine[flag] = data[flag]
    key = ",".join(sorted(data["run_ids"]))
    verdicts = state.setdefault("pairs", {}).setdefault(key, [])
    notes = state.setdefault("notes", [])
    stamp = {"actor_id": actor, "author": user.name, "at": timezone.now().isoformat()}
    verdict = data.get("verdict", {})
    if "choice" in verdict:
        verdicts.append(
            {
                **{
                    k: str(v) if k.endswith("run_id") else v for k, v in verdict.items()
                },
                "blind": verdict.get("blind", False),
                **stamp,
            }
        )
        mine["viewed"] = True
    elif "reason" in verdict:
        last = next((v for v in reversed(verdicts) if v["actor_id"] == actor), None)
        if last is None:
            raise ResultsReadError("No verdict to update", 400)
        last["reason"] = verdict["reason"]
    if "note" in data:
        notes.append(
            {
                **{k: str(v) if k == "run_id" else v for k, v in data["note"].items()},
                "id": str(uuid4()),
                **stamp,
            }
        )
    undo = data.get("undo", "")
    if undo == "verdict":
        for index in range(len(verdicts) - 1, -1, -1):
            if verdicts[index]["actor_id"] == actor:
                verdicts.pop(index)
                break
    elif undo.startswith("note:"):
        for note in notes[:]:
            if note["id"] == undo[5:]:
                if note["actor_id"] != actor:
                    raise PermissionDenied("Only the author can delete this note.")
                notes.remove(note)
    if len(json.dumps(state).encode()) > 262144:
        raise ResultsReadError("Review state exceeds the row limit", 400)
    record.state = state
    record.save(update_fields=["state"])
