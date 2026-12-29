"""Who can be mentioned in an Observe comment, and the mention mail."""

from collections.abc import Iterable
from typing import Any

import structlog

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tfc.routers import primary_required
from tfc.utils.email import email_helper
from tfc.utils.email_unsubscribe import OBSERVE_COMMENT_MENTIONS

logger = structlog.get_logger(__name__)

MENTION_EMAIL_TEMPLATE = "comment_mention_notification.html"


def mentionable_users(
    organization: Any, workspace: Workspace | None, user_ids: Iterable[Any]
) -> dict[Any, User]:
    """The active users among ``user_ids`` with an active membership here
    who can also access ``workspace`` (the commented project's workspace)."""
    memberships = OrganizationMembership.no_workspace_objects.filter(
        organization=organization,
        is_active=True,
        deleted=False,
        user__is_active=True,
        user_id__in=list(user_ids),
    ).select_related("user")
    users = {m.user_id: m.user for m in memberships}
    if workspace is None:
        # A project with no workspace is only seen from the organization's
        # default workspace (workspace_scope.project_workspace_scope_q), so
        # its mentions need access to that one, not just the organization.
        workspace = (
            Workspace.no_workspace_objects.filter(
                organization=organization, is_default=True, is_active=True
            )
            .order_by("created_at")
            .first()
        )
        if workspace is None:
            return {}
    return {
        user_id: user
        for user_id, user in users.items()
        if user.can_access_workspace(workspace)
    }


@primary_required
def _mention_recipient_emails(
    organization: Any, workspace: Workspace | None, recipient_ids: set[Any]
) -> list[str]:
    users = mentionable_users(organization, workspace, recipient_ids).values()
    return sorted({user.email for user in users if user.email})


def notify_observe_comment_mentions(
    *,
    actor: Any,
    organization: Any,
    workspace: Workspace | None,
    mentioned_user_ids: Iterable[Any],
    comment_text: str,
    context_name: str,
    item_label: str,
    item_url: str,
    notification_key: str,
) -> None:
    """Email the members of ``organization``/``workspace`` @mentioned in an
    Observe comment, skipping the author.

    Sent after commit, off the request thread unless the email backend is
    locmem; a delivery failure is logged, never raised.
    """
    actor_id = getattr(actor, "id", None)
    recipient_ids = {uid for uid in mentioned_user_ids or () if uid != actor_id}
    if not recipient_ids:
        return
    actor_name = getattr(actor, "name", None) or "Someone"

    def _send() -> None:
        try:
            recipient_emails = _mention_recipient_emails(
                organization, workspace, recipient_ids
            )
            if not recipient_emails:
                return
            email_helper(
                f"{actor_name} mentioned you in {context_name}",
                MENTION_EMAIL_TEMPLATE,
                {
                    "actor_name": actor_name,
                    "context_name": context_name,
                    "item_label": item_label,
                    "comment": comment_text,
                    "item_url": item_url,
                },
                recipient_emails,
                notification_category=OBSERVE_COMMENT_MENTIONS,
            )
            logger.info(
                "comment_mention_email_sent",
                notification_key=notification_key,
                recipient_count=len(recipient_emails),
            )
        except Exception:
            logger.exception(
                "comment_mention_email_failed", notification_key=notification_key
            )

    # Imported here to keep the views module out of this service's import graph.
    from model_hub.views.annotation_queues import (
        _run_annotation_discussion_notification_after_commit,
    )

    _run_annotation_discussion_notification_after_commit(
        _send, name=f"observe-comment-mention-{notification_key}"
    )
