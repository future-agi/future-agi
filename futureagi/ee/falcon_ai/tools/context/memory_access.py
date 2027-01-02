"""Live writer authorization at the shared-memory mutation boundary."""

import logging
import uuid

from django.db import transaction
from rest_framework.exceptions import ValidationError

from ai_tools.base import ToolContext, ToolResult

logger = logging.getLogger(__name__)

# No text is expected under a name: the last writer wins, as ever.
ANY_TEXT = object()


class MemoryChangedError(Exception):
    """Under this name stands another text than the one the user has seen."""


@transaction.atomic
def save_memory_value(
    memory_cls,
    *,
    organization,
    workspace,
    key,
    value,
    source,
    user,
    expected=ANY_TEXT,
):
    """Create or update a FalconMemory row without reusing a deleted row's ID.

    ``expected`` is the text that may be replaced, None when there should be none. The
    row is locked, so nobody can change it between this look and the write.
    """
    fields = {"value": value, "created_by": user, "source": source}
    # The key is unique per workspace. A legacy row owned by another
    # organization is a client error, and nothing of it is revealed.
    owner_id = (
        memory_cls.all_objects.filter(workspace=workspace, key=key)
        .values_list("organization_id", flat=True)
        .first()
    )
    if owner_id is not None and owner_id != organization.pk:
        raise ValidationError(
            {"key": ["This memory key cannot be saved in this workspace."]}
        )
    memory, created = memory_cls.all_objects.select_for_update().get_or_create(
        organization=organization, workspace=workspace, key=key, defaults=fields
    )
    if created:
        return memory, True

    if memory.deleted:
        # Free the unique key without reusing the deleted memory's public ID.
        memory.key = f"deleted-{uuid.uuid4().hex}"
        memory.save(update_fields=["key"])
        replacement = memory_cls.all_objects.create(
            organization=organization, workspace=workspace, key=key, **fields
        )
        return replacement, True

    if expected is not ANY_TEXT and memory.value not in (expected, value):
        raise MemoryChangedError
    for field, new_value in fields.items():
        setattr(memory, field, new_value)
    memory.save(update_fields=[*fields, "updated_at"])
    return memory, False


def memory_write_denial(context: ToolContext) -> ToolResult | None:
    """Fail closed; cached admission and background status never grant writes."""
    from accounts.models.user import User
    from accounts.models.workspace import Workspace

    try:
        if (
            context.user is not None
            and context.organization is not None
            and context.workspace is not None
        ):
            # Fetch both objects anew: permission helpers must not run against
            # a cached principal or a workspace that moved organizations.
            current_user = User.objects.filter(
                pk=context.user.pk, is_active=True
            ).first()
            current_workspace = Workspace.objects.filter(
                pk=context.workspace.pk,
                organization_id=context.organization.pk,
                is_active=True,
            ).first()
            if (
                current_user is not None
                and current_workspace is not None
                and current_user.can_write_to_workspace(current_workspace)
            ):
                return None
    except Exception:  # noqa: BLE001 - fail closed; the cause is not exposed
        # Authorization lookup failures must not fall through to an ORM write.
        logger.warning("Failed to verify Falcon memory write access")

    return ToolResult.permission_denied(
        "Workspace write access is required to change shared memories."
    )
