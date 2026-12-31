import copy
import uuid

from django.db import models

from accounts.models import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.default_prompt_templates import DEFAULT_SAMPLE_PROMPT_TEMPLATES
from tfc.utils.base_model import BaseModel


class PromptBaseTemplate(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="prompt_base_templates",
        null=True,
        blank=True,
    )
    is_sample = models.BooleanField(default=False)
    prompt_version = models.ForeignKey(
        "model_hub.PromptVersion",
        on_delete=models.CASCADE,
        related_name="prompt_base_templates",
        null=True,
        blank=True,
    )
    category = models.CharField(max_length=255, null=True, blank=True)
    prompt_config_snapshot = models.JSONField(default=list, null=True, blank=True)
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="prompt_base_templates",
        null=True,
        blank=True,
    )

    created_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="prompt_base_templates",
        null=True,
        blank=True,
    )

    def __str__(self):
        return f"Prompt Base Template {self.id}"

    @classmethod
    def create_default_sample_templates(cls):
        """Create missing global starter templates and update outdated ones.

        Returns only the templates created. Only global sample rows are ever
        read or written, so a template a user saved under the same name stays
        as it is.
        """
        from tfc.middleware.workspace_context import (
            clear_workspace_context,
            get_current_organization,
            get_current_user,
            get_current_workspace,
            no_workspace_access_bound,
            set_workspace_context,
        )

        created_templates = []
        current_workspace = get_current_workspace()
        current_organization = get_current_organization()
        current_user = get_current_user()
        no_workspace_access = no_workspace_access_bound()
        clear_workspace_context()
        try:
            for spec in DEFAULT_SAMPLE_PROMPT_TEMPLATES:
                existing = cls.no_workspace_objects.filter(
                    name=spec["name"],
                    organization__isnull=True,
                    workspace__isnull=True,
                    is_sample=True,
                    deleted=False,
                ).first()
                if existing is not None:
                    if (
                        existing.category != spec["category"]
                        or existing.prompt_config_snapshot
                        != spec["prompt_config_snapshot"]
                    ):
                        existing.category = spec["category"]
                        existing.prompt_config_snapshot = copy.deepcopy(
                            spec["prompt_config_snapshot"]
                        )
                        existing.save(
                            update_fields=[
                                "category",
                                "prompt_config_snapshot",
                                "updated_at",
                            ]
                        )
                    continue
                template = cls.no_workspace_objects.create(
                    name=spec["name"],
                    organization=None,
                    workspace=None,
                    created_by=None,
                    is_sample=True,
                    category=spec["category"],
                    prompt_config_snapshot=copy.deepcopy(
                        spec["prompt_config_snapshot"]
                    ),
                )
                created_templates.append(template)
        finally:
            set_workspace_context(
                workspace=current_workspace,
                organization=current_organization,
                user=current_user,
                no_workspace_access=no_workspace_access,
            )
        return created_templates

    class Meta:
        db_table = "model_hub_prompt_base_template"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["name", "organization", "workspace"],
                condition=models.Q(deleted=False),
                name="unique_prompt_base_template_name_organization_workspace_not_deleted",
            )
        ]

        indexes = [
            models.Index(fields=["organization", "workspace", "created_at"]),
        ]
