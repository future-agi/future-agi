"""The ``no_workspace_access`` mark on a socket.

A socket carries the mark in its organization when HTTP authentication would
mark the user's requests there (accounts.authentication): the user is below
organization Admin and has no seat in an active workspace of the organization.
Each consumer sets the mark where it resolves its organization
(``mark_socket``) and then checks it (``refuse_marked_socket``): a marked
socket on a route off the allowlist in accounts.no_workspace_access is accepted
only to be closed with ``NO_WORKSPACE_ACCESS_CLOSE_CODE`` and the reason
``no_workspace_access``. A socket without the mark is never checked.
"""

from uuid import UUID

import structlog
from channels.db import database_sync_to_async

from accounts.no_workspace_access import (
    NO_WORKSPACE_ACCESS_CODE,
    socket_allowed_without_workspace,
    socket_route_name,
)
from sockets.membership import MEMBERSHIP_CLOSE_CODE
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS

logger = structlog.get_logger(__name__)

#: A close code the frontend socket clients treat as final, so they do not
#: reconnect; the close reason carries the stable code.
NO_WORKSPACE_ACCESS_CLOSE_CODE = MEMBERSHIP_CLOSE_CODE


def has_no_workspace_seat(user, organization_id):
    """Whether ``user`` is below organization Admin with no seat in an active
    workspace of the organization ``organization_id``.

    False when the organization does not exist. Synchronous; call it from a
    database thread.
    """
    from accounts.models.organization import Organization
    from accounts.models.workspace import WorkspaceMembership

    organization = Organization.objects.filter(id=organization_id).first()
    if organization is None or user is None:
        return False
    if user.has_global_workspace_access(organization):
        return False
    return not WorkspaceMembership.no_workspace_objects.filter(
        user=user,
        workspace__organization=organization,
        workspace__is_active=True,
        workspace__deleted=False,
        is_active=True,
    ).exists()


def workspace_organization_id(workspace_id):
    """The organization of the active workspace ``workspace_id``, or None for a
    missing, inactive or malformed id. Synchronous; call it from a database
    thread."""
    from accounts.models.workspace import Workspace

    try:
        workspace_id = UUID(str(workspace_id))
    except ValueError:
        return None
    return (
        Workspace.no_workspace_objects.filter(id=workspace_id, is_active=True)
        .values_list("organization_id", flat=True)
        .first()
    )


async def mark_socket(scope, user, organization_id):
    """Set the ``no_workspace_access`` mark of socket ``scope`` for the
    organization its consumer resolved."""
    marked = False
    if organization_id is not None:
        marked = await database_sync_to_async(has_no_workspace_seat)(
            user, organization_id
        )
    scope[NO_WORKSPACE_ACCESS] = marked


async def refuse_marked_socket(consumer):
    """Close the socket of ``consumer`` when it carries the mark on a route off
    the allowlist, and return whether it was closed."""
    scope = consumer.scope
    if scope.get(NO_WORKSPACE_ACCESS) is not True:
        return False
    if socket_allowed_without_workspace(scope):
        return False
    logger.info(
        "websocket_connect_refused",
        reason=NO_WORKSPACE_ACCESS_CODE,
        route=socket_route_name(scope),
    )
    # A frame the client sends before it reads the close is not answered: a
    # closed membership guard answers no frame.
    membership = getattr(consumer, "_membership", None)
    if membership is not None:
        membership.closed = True
    # Accepted first, so a browser sees the close code and its reason.
    await consumer.accept()
    await consumer.base_send(
        {
            "type": "websocket.close",
            "code": NO_WORKSPACE_ACCESS_CLOSE_CODE,
            "reason": NO_WORKSPACE_ACCESS_CODE,
        }
    )
    return True
