"""Choose sampling semantics at the API boundary, never on replay or reconcile."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from django.conf import settings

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
    if policy is None:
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

    old: dict | None = stored.sampling_policy if stored is not None else None
    marked = (old or {}).get(ATTRIBUTE_SEMANTICS) == OVERFLOW_V1
    eligible = project is not None and project.trace_type == "observe"
    enabled = (
        eligible and getattr(settings, "EVAL_SAMPLING_ATTRIBUTE_SEMANTICS", 1) == 2
    )
    if ATTRIBUTE_SEMANTICS in policy:
        if policy[ATTRIBUTE_SEMANTICS] != OVERFLOW_V1:
            raise InvalidSamplingPolicy("attribute_semantics must be overflow-v1.")
        if not eligible or (not enabled and not marked):
            raise InvalidSamplingPolicy(
                "overflow-v1 is not enabled for this sampling population."
            )

    # Before allowing a rollout switch to redraw anything, compare the incoming
    # population with the stored one *under the same marker*. An old client may
    # omit it, or send a defaulted rule rate as a JSON float (100 -> 100.0).
    # Predicate literals, in contrast, are type-sensitive and never coerced.
    if (
        stored is not None
        and old is not None
        and (ATTRIBUTE_SEMANTICS not in policy or marked)
        and (not marked or eligible)
    ):
        from tracer.services.eval_tasks.sampling.service import task_policy

        pinned = {**policy, ATTRIBUTE_SEMANTICS: OVERFLOW_V1} if marked else policy
        try:
            prior, version = task_policy(stored, now=now)
        except InvalidSamplingPolicy:
            if (
                pinned == old
                and project is not None
                and project.pk == stored.project_id
                and row_type == stored.row_type
                and filters == stored.filters
            ):
                return normalize(pinned)
        else:
            try:
                candidate = normalize(pinned)
            except InvalidSamplingPolicy:
                # A new cell quota for a present non-scalar only validates
                # under the new marker. Validate again under the chosen mode.
                pass
            else:
                for rule, previous in zip(
                    [candidate["default"], *candidate["strata"]],
                    [prior["default"], *prior["strata"]],
                    strict=False,
                ):
                    if "rate" in rule and previous.get("rate") == rule["rate"]:
                        rule["rate"] = previous["rate"]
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
    chosen = {**policy, ATTRIBUTE_SEMANTICS: OVERFLOW_V1} if enabled else policy
    return normalize(chosen)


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
