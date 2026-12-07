"""What a request with an organization but no workspace may read.

Authentication stores ``request.organization_level`` next to
``request.workspace`` and ``request.organization``. With no workspace, an
organization Admin or Owner reads across the organization, as writes with no
workspace already require. Anyone else reads nothing that is scoped to a
workspace. A request without the level attribute counts as below Admin. A
request with no organization keeps its existing behaviour.

Authentication also records the outcome in the request context
(``tfc.middleware.workspace_context``), where the model managers and the
shared scope helpers read it. Code outside a request (management commands,
Celery, Temporal, migrations, Django admin) never records it and is unchanged.
"""

from django.db.models import Q

from tfc.constants.levels import Level
from tfc.middleware.workspace_context import get_workspace_reads_closed


def reads_without_workspace_allowed(request):
    """True when ``request`` has no workspace and may read organization-wide."""
    if getattr(request, "organization", None) is None:
        return False
    if getattr(request, "workspace", None) is not None:
        return False
    level = getattr(request, "organization_level", None)
    if isinstance(level, bool) or not isinstance(level, int | float):
        return False
    return level >= Level.ADMIN


def workspace_reads_closed(request):
    """True when workspace-scoped reads for ``request`` must return nothing."""
    return (
        request is not None
        and getattr(request, "organization", None) is not None
        and getattr(request, "workspace", None) is None
        and not reads_without_workspace_allowed(request)
    )


def closed_without_workspace(workspace=None):
    """True when ``workspace`` is None and the current request reads nothing then.

    For shared helpers that background code also calls, with a workspace or a
    stand-in request: only the flag authentication set for this request closes
    them, so code outside a request is unchanged.
    """
    return workspace is None and get_workspace_reads_closed()


def no_rows_q() -> Q:
    """A filter that matches no row."""
    return Q(pk__in=[])
