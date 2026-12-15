"""Fail-closed workspace scope for reads that have no request at hand.

Authentication marks a request whose caller is below organization Admin and
has no usable workspace (``no_workspace_access``) and binds that mark for the
request. Code that builds a queryset without the request object, such as a
related-field selector or a model method, uses :func:`empty_workspace_filter`
to answer the same as the model managers: no workspace-owned rows. A context
with no mark (tasks, jobs, management commands) is unchanged. These helpers
never choose a workspace or grant access.
"""

from functools import cache

from django.db.models import Q

from tfc.middleware.workspace_context import (
    get_current_workspace,
    no_workspace_access_bound,
)
from tfc.utils.base_viewset import no_rows_q


def empty_workspace_filter():
    """A filter matching no row while the bound context is a marked request
    with no workspace bound; ``Q()`` otherwise."""
    if get_current_workspace() is None and no_workspace_access_bound():
        return no_rows_q()
    return Q()


@cache
def model_has_workspace_data(model):
    """Whether ``model``'s rows belong to a workspace, directly or through a
    forward relation (a Row through its Dataset), without querying rows.

    Follows only concrete forward relations, never reverse ones (an
    organization is not workspace-owned). Workspace memberships are
    authorization metadata, which the access check itself must read, so they
    do not count.
    """
    if model._meta.label_lower == "accounts.workspacemembership":
        return False

    pending = [model]
    visited = set()
    while pending:
        candidate = pending.pop()
        if candidate in visited:
            continue
        visited.add(candidate)
        for field in candidate._meta.fields:
            if field.name == "workspace":
                return True
            if field.is_relation and field.related_model is not None:
                pending.append(field.related_model)
    return False


__all__ = ["empty_workspace_filter", "model_has_workspace_data"]
