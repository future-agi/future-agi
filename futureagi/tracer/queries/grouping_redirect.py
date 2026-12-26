"""Resolve soft-deleted F6 group URLs to an active group in the same project."""

from tracer.models.trace_error_analysis import TraceErrorGroup

# Merges a redirect follows, from a retired issue to the live one it was merged into.
# Reads that walk merges back, from a live issue to the issues merged into it, stop at
# the same count, so both directions name the same issue.
MAX_ISSUE_REDIRECT_EDGES = 100


def resolve_issue_redirect(cluster_id: str, project_ids: list[str]) -> dict | None:
    original = (
        TraceErrorGroup.all_objects.filter(
            cluster_id=cluster_id,
            project_id__in=project_ids,
            target_type="error_feed",
        )
        .order_by("deleted")
        .first()
    )
    if original is None:
        return None

    current = resolve_issue_row(original)
    if current is None:
        return None
    return {
        "requested_cluster_id": original.cluster_id,
        "resolved_cluster_id": current.cluster_id,
    }


def resolve_issue_row(original: TraceErrorGroup) -> TraceErrorGroup | None:
    current = original
    visited = {original.pk}
    for _ in range(MAX_ISSUE_REDIRECT_EDGES):
        if not current.deleted:
            return current
        if current.redirect_to_id is None:
            return None
        following = TraceErrorGroup.all_objects.filter(
            pk=current.redirect_to_id,
            project_id=original.project_id,
            target_type="error_feed",
        ).first()
        if following is None or following.pk in visited:
            return None
        visited.add(following.pk)
        current = following
    # Still retired after the last merge it may follow: never read one more.
    if current.deleted:
        return None
    return current
