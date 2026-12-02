"""Choose sampling semantics at the API boundary, never on replay or reconcile."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tracer.services.eval_tasks.sampling.policy import (
    ATTRIBUTE_SEMANTICS,
    OVERFLOW_V1,
    InvalidSamplingPolicy,
    policy_task_filters,
    policy_version,
    validate_policy,
)

if TYPE_CHECKING:
    from tracer.models.eval_task import EvalTask
    from tracer.models.project import Project


def resolve_attribute_semantics(
    policy: dict | None,
    *,
    stored: EvalTask | None,
    project: Project | None,
    row_type: str,
    filters: dict | None,
) -> dict | None:
    raw = stored.sampling_policy if stored is not None else None
    if raw is not None and not isinstance(raw, dict):
        raise InvalidSamplingPolicy("Invalid stored sampling policy.")
    old: dict | None = raw
    marker = (old or {}).get(ATTRIBUTE_SEMANTICS)
    if old and ATTRIBUTE_SEMANTICS in old and marker != OVERFLOW_V1:
        raise InvalidSamplingPolicy("Unsupported stored attribute_semantics.")
    marked = marker == OVERFLOW_V1
    if policy is None:
        if marked:
            raise InvalidSamplingPolicy("Cannot clear a pinned sampling population.")
        return None
    now = datetime.now(UTC)

    def normalize(candidate: dict) -> dict:
        result = validate_policy(
            candidate,
            now=now,
            row_type=row_type,
            contact_attribute=getattr(project, "sampling_contact_attribute", ""),
        )
        assert result is not None
        return result

    eligible = project is not None and project.trace_type == "observe"
    if ATTRIBUTE_SEMANTICS in policy:
        if policy[ATTRIBUTE_SEMANTICS] != OVERFLOW_V1:
            raise InvalidSamplingPolicy("attribute_semantics must be overflow-v1.")
        if not eligible or not marked:
            raise InvalidSamplingPolicy(
                "overflow-v1 is not enabled for this sampling population."
            )

    # Compare only under the existing pin. Reuse the actual stored JSON when
    # the wire parser represented an unchanged default rate as 100.0 instead
    # of 100. Predicate literal types are significant and never normalized.
    if stored is not None and old is not None and (not marked or eligible):
        from tracer.services.eval_tasks.sampling.service import task_policy

        pinned = {**policy, ATTRIBUTE_SEMANTICS: OVERFLOW_V1} if marked else policy
        candidate = normalize(pinned)
        try:
            prior, version = task_policy(stored, now=now)
        except InvalidSamplingPolicy:
            if marked:
                raise
        else:
            for rule, previous in zip(
                [candidate["default"], *candidate["strata"]],
                [prior["default"], *prior["strata"]],
                strict=False,
            ):
                if "rate" in rule and previous.get("rate") == rule["rate"]:
                    rule["rate"] = previous["rate"]
            if (
                "prn_start" in candidate
                and prior.get("prn_start") == candidate["prn_start"]
            ):
                candidate["prn_start"] = prior["prn_start"]
            if (
                policy_version(
                    candidate,
                    project_id=str(getattr(project, "pk", None)),
                    row_type=row_type,
                    filters=policy_task_filters(filters),
                )
                == version
            ):
                return old
    # Compatibility image: even an explicit marker or an out-of-band setting
    # cannot create a new marked population (or downgrade an existing pin).
    if marked:
        raise InvalidSamplingPolicy(
            "Cannot change a pinned population in this release."
        )
    return normalize(policy)


def validate_fresh_run(task: EvalTask) -> None:
    """Called with the task row locked, the same lock that serializes freeze.

    soft_delete_live operates on *all* versions' entries, not just those of
    today's task policy. Marked history is read-compatible, not an approved
    destructive operation in this compatibility stage.
    """
    policy = validate_policy(
        task.sampling_policy,
        row_type=task.row_type,
        contact_attribute=task.project.sampling_contact_attribute
        if task.sampling_policy and task.project_id
        else "",
    )
    if (policy and ATTRIBUTE_SEMANTICS in policy) or task.sampling_cohorts.filter(
        policy__has_key=ATTRIBUTE_SEMANTICS
    ).exists():
        raise InvalidSamplingPolicy(
            "A fresh run cannot delete a marked sampling history in this release."
        )


def scoped_edit_filters(stored: EvalTask, project_id: object, filters: dict) -> dict:
    """The UI echoes project_id even on older tasks saved without that wrapper.

    It is redundant with the scoped project FK. Preserve its presence/absence
    instead of changing a frozen hash when the edit otherwise matches.
    """
    prior = stored.filters or {}
    if str(stored.project_id) != str(project_id):
        return filters
    if any(
        str(f.get("project_id", project_id)) != str(project_id)
        for f in (prior, filters)
    ):
        return filters
    if {k: v for k, v in prior.items() if k != "project_id"} != {
        k: v for k, v in filters.items() if k != "project_id"
    }:
        return filters
    return (
        {**filters, "project_id": prior["project_id"]}
        if "project_id" in prior
        else {k: v for k, v in filters.items() if k != "project_id"}
    )


def resolve_policy_update(stored: EvalTask | None, changes: dict) -> None:
    """Resolve the effective population even when only a row filter changes."""
    if not {"sampling_policy", "project", "row_type", "filters"}.intersection(changes):
        return
    old = getattr(stored, "sampling_policy", None)
    project = changes.get("project", getattr(stored, "project", None))
    if (
        stored is not None
        and old
        and changes.get("sampling_policy", old) is not None
        and "filters" in changes
    ):
        changes["filters"] = scoped_edit_filters(
            stored,
            getattr(project, "pk", None),
            policy_task_filters(changes["filters"]),
        )
    result = resolve_attribute_semantics(
        changes.get("sampling_policy", old),
        stored=stored,
        project=project,
        row_type=changes.get("row_type", getattr(stored, "row_type", "spans")),
        filters=changes.get("filters", getattr(stored, "filters", None)),
    )
    if "sampling_policy" in changes or result != old:
        changes["sampling_policy"] = result
