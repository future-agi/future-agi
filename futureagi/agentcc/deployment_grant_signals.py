"""Hooks that end a deployment grant's key when its row or its workspace goes.

A grant's scope lives on its row (the key sync derives ``scopes=models`` from
it), so a key left ACTIVE after its row is gone would reload unscoped. And a
workspace that is deleted or deactivated takes its grants with it. Bulk
queryset updates bypass signals; callers doing those call the service
(``revoke_org_grants``, ``revoke_workspace_grants``) themselves.
"""

from django.db import transaction
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone


@receiver(
    pre_delete,
    sender="prism.AgentccDeploymentGrant",
    dispatch_uid="agentcc_deployment_grant_key_revoked_on_delete",
)
def revoke_key_of_deleted_grant(sender, instance, using, **kwargs):
    """A hard delete of a grant row (an admin's bulk delete, a queryset
    delete, or the CASCADE from its parent key or workspace) revokes the
    grant's key, here and at the gateway once the delete commits. on_delete
    stays CASCADE."""
    from agentcc.models import AgentccAPIKey
    from agentcc.services import deployment_grants

    keys = AgentccAPIKey._base_manager.using(using).filter(pk=instance.api_key_id)
    gateway_key_id = keys.values_list("gateway_key_id", flat=True).first()
    keys.exclude(status=AgentccAPIKey.REVOKED).update(
        status=AgentccAPIKey.REVOKED, updated_at=timezone.now()
    )
    if gateway_key_id:
        transaction.on_commit(
            lambda: deployment_grants._revoke_on_gateway(gateway_key_id),
            using=using,
            robust=True,
        )


@receiver(
    post_save,
    sender="accounts.Workspace",
    dispatch_uid="agentcc_deployment_grants_workspace_inactive",
)
def revoke_grants_of_inactive_workspace(sender, instance, created, **kwargs):
    if not created and not instance.is_active:
        from agentcc.services import deployment_grants

        deployment_grants.revoke_workspace_grants(instance)
