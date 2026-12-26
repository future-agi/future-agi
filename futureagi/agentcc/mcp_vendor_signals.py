"""Membership deletion/deactivation hooks for partner connection offboarding.

Bulk queryset mutations bypass Django signals; callers performing those must
call ``offboard_member`` explicitly. Credential issuance always rechecks membership.
"""

from __future__ import annotations

from functools import partial

from django.db import transaction
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver


@receiver(
    post_save,
    sender="accounts.OrganizationMembership",
    dispatch_uid="agentcc_vendor_member_inactive",
)
def member_inactive(sender: object, instance: object, **kwargs: object) -> None:
    """Queue partner offboarding on commit when an organization membership is deactivated."""
    if not getattr(instance, "is_active", True) or getattr(instance, "deleted", False):
        from agentcc.services.mcp_vendor_connections import offboard_member

        using = kwargs.get("using")
        transaction.on_commit(
            partial(
                offboard_member,
                getattr(instance, "organization_id", None),
                getattr(instance, "user_id", None),
            ),
            using=using if isinstance(using, str) else None,
        )


@receiver(
    pre_delete,
    sender="accounts.OrganizationMembership",
    dispatch_uid="agentcc_vendor_member_deleted",
)
def member_deleted(sender: object, instance: object, **kwargs: object) -> None:
    """Queue partner offboarding on commit when an organization membership is deleted."""
    from agentcc.services.mcp_vendor_connections import offboard_member

    using = kwargs.get("using")
    transaction.on_commit(
        partial(
            offboard_member,
            getattr(instance, "organization_id", None),
            getattr(instance, "user_id", None),
        ),
        using=using if isinstance(using, str) else None,
    )
