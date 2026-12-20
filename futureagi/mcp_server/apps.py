from typing import Any

from django.apps import AppConfig
from django.db.models.signals import post_save, pre_delete, pre_save


def _invalidate_mcp_connections_for_deleted_api_key(
    sender: Any,
    instance: Any,
    **kwargs: Any,
) -> None:
    from mcp_server.oauth_revocation import invalidate_connections_for_api_key

    invalidate_connections_for_api_key(getattr(instance, "pk", None))


def _mark_user_deactivation_for_mcp_revocation(
    sender: Any,
    instance: Any,
    raw: bool = False,
    **kwargs: Any,
) -> None:
    if raw or not getattr(instance, "pk", None):
        return
    if getattr(instance, "is_active", True):
        return
    was_active = (
        sender._base_manager.filter(pk=instance.pk)
        .values_list("is_active", flat=True)
        .first()
    )
    if was_active:
        instance._revoke_mcp_oauth_grants = True


def _revoke_mcp_grants_on_user_post_save(
    sender: Any,
    instance: Any,
    created: bool = False,
    **kwargs: Any,
) -> None:
    if created or not getattr(instance, "_revoke_mcp_oauth_grants", False):
        return
    instance._revoke_mcp_oauth_grants = False
    from mcp_server.oauth_revocation import revoke_mcp_oauth_grants

    revoke_mcp_oauth_grants(user_id=instance.pk)


def _revoke_mcp_grants_on_user_delete(
    sender: Any,
    instance: Any,
    **kwargs: Any,
) -> None:
    user_id = getattr(instance, "pk", None)
    if user_id is None:
        return
    from mcp_server.oauth_revocation import revoke_mcp_oauth_grants

    revoke_mcp_oauth_grants(user_id=user_id)


def _mark_membership_deactivation_for_mcp_revocation(
    sender: Any,
    instance: Any,
    raw: bool = False,
    **kwargs: Any,
) -> None:
    if raw or not getattr(instance, "pk", None):
        return
    if getattr(instance, "is_active", True) and not getattr(instance, "deleted", False):
        return
    prev = (
        sender._base_manager.filter(pk=instance.pk)
        .values_list("is_active", "deleted")
        .first()
    )
    if prev is None:
        return
    was_active, was_deleted = prev
    if (was_active and not getattr(instance, "is_active", True)) or (
        not was_deleted and getattr(instance, "deleted", False)
    ):
        instance._revoke_mcp_oauth_grants = True


def _revoke_mcp_grants_on_membership_post_save(
    sender: Any,
    instance: Any,
    created: bool = False,
    **kwargs: Any,
) -> None:
    if created or not getattr(instance, "_revoke_mcp_oauth_grants", False):
        return
    instance._revoke_mcp_oauth_grants = False
    from mcp_server.oauth_revocation import revoke_mcp_oauth_grants

    revoke_mcp_oauth_grants(
        user_id=getattr(instance, "user_id", None),
        organization_id=getattr(instance, "organization_id", None),
    )


def _revoke_mcp_grants_on_membership_delete(
    sender: Any,
    instance: Any,
    **kwargs: Any,
) -> None:
    user_id = getattr(instance, "user_id", None)
    organization_id = getattr(instance, "organization_id", None)
    if user_id is None or organization_id is None:
        return
    from mcp_server.oauth_revocation import revoke_mcp_oauth_grants

    revoke_mcp_oauth_grants(user_id=user_id, organization_id=organization_id)


class McpServerConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "mcp_server"
    verbose_name = "MCP Server"

    def ready(self) -> None:
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import OrgApiKey, User

        pre_delete.connect(
            _invalidate_mcp_connections_for_deleted_api_key,
            sender=OrgApiKey,
            dispatch_uid="mcp_server_invalidate_connections_for_deleted_api_key",
        )
        pre_save.connect(
            _mark_user_deactivation_for_mcp_revocation,
            sender=User,
            dispatch_uid="mcp_server_mark_user_deactivation",
        )
        post_save.connect(
            _revoke_mcp_grants_on_user_post_save,
            sender=User,
            dispatch_uid="mcp_server_revoke_grants_on_user_deactivation",
        )
        pre_delete.connect(
            _revoke_mcp_grants_on_user_delete,
            sender=User,
            dispatch_uid="mcp_server_revoke_grants_on_user_delete",
        )
        pre_save.connect(
            _mark_membership_deactivation_for_mcp_revocation,
            sender=OrganizationMembership,
            dispatch_uid="mcp_server_mark_membership_deactivation",
        )
        post_save.connect(
            _revoke_mcp_grants_on_membership_post_save,
            sender=OrganizationMembership,
            dispatch_uid="mcp_server_revoke_grants_on_membership_deactivation",
        )
        pre_delete.connect(
            _revoke_mcp_grants_on_membership_delete,
            sender=OrganizationMembership,
            dispatch_uid="mcp_server_revoke_grants_on_membership_delete",
        )
