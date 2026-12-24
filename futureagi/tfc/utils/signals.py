import structlog
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_workspace,
)

logger = structlog.get_logger(__name__)


def _can_assign_organization(instance, organization):
    if not organization:
        return False
    if getattr(instance, "disable_auto_organization_assignment", False):
        return False
    # User.organization is nullable (e.g. awaiting activation or after an
    # organization row is deleted via SET_NULL); never silently attach a user
    # to whatever organization happens to be in thread-local context.
    if getattr(instance._meta, "label_lower", "") == "accounts.user":
        return False
    return True


def _can_assign_workspace(instance, workspace):
    if getattr(instance, "disable_auto_workspace_assignment", False):
        return False
    if getattr(instance._meta, "label_lower", "") == "usage.usageeventlog":
        return False
    if not workspace:
        return False
    if not hasattr(instance, "organization_id"):
        return True
    if not instance.organization_id:
        return True
    return workspace.organization_id == instance.organization_id


@receiver(pre_save)
def auto_assign_workspace(sender, instance, **kwargs):
    """
    Signal to automatically assign workspace and organization from thread-local context.
    Works for all models that have a workspace / organization field.
    """
    current_workspace = get_current_workspace()
    current_organization = get_current_organization()

    # Check if the model has a workspace field (not just a property)
    if hasattr(instance, "workspace") and hasattr(instance, "workspace_id"):
        if (
            not instance.pk
            and not instance.workspace_id
            and _can_assign_workspace(instance, current_workspace)
        ):
            instance.workspace = current_workspace
            logger.debug(
                f"Auto-assigned workspace {getattr(current_workspace, 'id', None)} to new {instance.__class__.__name__}"
            )

    # Read organization_id before the descriptor: with an id set, the descriptor
    # loads the full Organization row, which fails on a pre-migration schema.
    if (
        hasattr(instance, "organization_id")
        and not instance.pk
        and not instance.organization_id
        and _can_assign_organization(instance, current_organization)
        and hasattr(instance, "organization")
    ):
        instance.organization = current_organization
        logger.debug(
            f"Auto-assigned organization {getattr(current_organization, 'id', None)} to new {instance.__class__.__name__}"
        )


@receiver(post_save)
def ensure_workspace_after_save(sender, instance, created, **kwargs):
    """
    Signal to ensure workspace and organization are set after saving.
    Handles cases where pre_save didn't work or for updates.
    """
    if kwargs.get("update_fields"):
        return
    # AgentccAPIKey (app_label="prism") binds thread-local organization/workspace
    # context prior to INSERT in AgentccAPIKey.save(); its ownership scope is
    # immutable after creation, so post-save backfill must never mutate a key.
    if getattr(instance._meta, "label_lower", "") == "prism.agentccapikey":
        return

    needs_workspace = (
        hasattr(instance, "workspace")
        and hasattr(instance, "workspace_id")
        and not instance.workspace_id
    )

    needs_organization = (
        hasattr(instance, "organization_id")
        and not instance.organization_id
        and hasattr(instance, "organization")
    )

    if not (needs_workspace or needs_organization):
        return

    current_workspace = get_current_workspace()
    current_organization = get_current_organization()

    update_fields = []

    if needs_workspace and _can_assign_workspace(instance, current_workspace):
        instance.workspace = current_workspace
        update_fields.append("workspace")
        logger.info(
            f"Assigned workspace {getattr(current_workspace, 'id', None)} to {instance.__class__.__name__} {instance.pk}"
        )

    if needs_organization and _can_assign_organization(instance, current_organization):
        instance.organization = current_organization
        update_fields.append("organization")
        logger.info(
            f"Assigned organization {getattr(current_organization, 'id', None)} to {instance.__class__.__name__} {instance.pk}"
        )

    if update_fields:
        instance.save(update_fields=update_fields)
