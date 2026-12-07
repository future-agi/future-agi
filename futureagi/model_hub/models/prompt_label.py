import uuid
from enum import Enum

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


class LabelTypeChoices(Enum):
    SYSTEM = "system"
    CUSTOM = "custom"

    @classmethod
    def get_choices(cls):
        return [(tag.value, tag.name.replace("_", " ").title()) for tag in cls]


class PromptLabel(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="prompt_labels",
        null=True,
        blank=True,
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="prompt_labels",
        null=True,
        blank=True,
    )
    name = models.CharField(max_length=2000)
    type = models.CharField(max_length=20, choices=LabelTypeChoices.get_choices())
    metadata = models.JSONField(default=dict, null=True, blank=True)

    def __str__(self):
        return self.name

    @classmethod
    def create_default_system_labels(cls, _organization=None):
        """Create the global Production, Staging, and Development system labels."""
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            get_current_organization,
            get_current_organization_level,
            get_current_user,
            get_current_workspace,
            get_workspace_reads_closed,
            set_workspace_context,
        )

        default_labels = ["Production", "Staging", "Development"]
        created_labels = []
        current_workspace = get_current_workspace()
        current_organization = get_current_organization()
        current_user = get_current_user()
        current_level = get_current_organization_level()
        current_closed = get_workspace_reads_closed()
        clear_workspace_context()
        try:
            for label_name in default_labels:
                label, created = cls.no_workspace_objects.get_or_create(
                    name=label_name,
                    organization=None,
                    type=LabelTypeChoices.SYSTEM.value,
                    defaults={
                        "workspace": None,
                        "metadata": {
                            "description": f"Default {label_name.lower()} environment label"
                        },
                    },
                )
                if created:
                    created_labels.append(label)
        finally:
            set_workspace_context(
                workspace=current_workspace,
                organization=current_organization,
                user=current_user,
                organization_level=current_level,
                reads_closed=current_closed,
            )
        return created_labels

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name", "workspace"],
                condition=Q(deleted=False),
                name="unique_label_name_per_org_active",
            ),
            models.UniqueConstraint(
                fields=["name"],
                condition=Q(
                    organization__isnull=True,
                    type=LabelTypeChoices.SYSTEM.value,
                    deleted=False,
                ),
                name="unique_global_system_label_name",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "type"]),
            models.Index(fields=["name"]),
        ]


class PromptLabelEventAction(models.TextChoices):
    ADD = "add", "Add"
    MOVE = "move", "Move"
    REMOVE = "remove", "Remove"


class PromptLabelEventActorKind(models.TextChoices):
    USER = "user", "User"
    SYSTEM_KEY = "system_key", "System API key"


class PromptLabelEventQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise TypeError("Prompt label events are append-only")

    def delete(self):
        raise TypeError("Prompt label events are append-only")


class PromptLabelEvent(models.Model):
    """One add, move or removal of a label on a prompt version; insert-only.

    Deleting a version, label or user still cascades: Django runs cascades
    through the base manager, and the read-only admin refuses deletes on its
    own pages only.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # No database constraint on either version column: a constraint check
    # locks the referenced version at commit. A remove event can name a
    # sibling version the request never locked (a label left on two
    # versions), and set_default and eval-result writes lock a version and
    # then update its siblings, so the check could deadlock with them.
    # Django still cascades or nulls these on delete.
    version = models.ForeignKey(
        "model_hub.PromptVersion",
        on_delete=models.CASCADE,
        related_name="label_events",
        db_constraint=False,
    )
    label = models.ForeignKey(
        PromptLabel, on_delete=models.CASCADE, related_name="events"
    )
    action = models.CharField(max_length=10, choices=PromptLabelEventAction.choices)
    at = models.DateTimeField(default=timezone.now)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="prompt_label_events",
    )
    # A system API key signs in as the organization's earliest user, who did
    # not make the change, so its events have no actor.
    actor_kind = models.CharField(
        max_length=20,
        choices=PromptLabelEventActorKind.choices,
        default=PromptLabelEventActorKind.USER,
    )
    # The version the label left when this event is a move.
    moved_from = models.ForeignKey(
        "model_hub.PromptVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        db_constraint=False,
    )

    objects = PromptLabelEventQuerySet.as_manager()

    class Meta:
        indexes = [
            models.Index(
                fields=["version", "at"], name="prompt_label_event_ver_at_idx"
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise TypeError("Prompt label events are append-only")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError("Prompt label events are append-only")
