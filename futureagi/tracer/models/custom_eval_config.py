import uuid

from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.eval_groups import EvalGroup
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.evaluation import Evaluation
from tfc.utils.base_model import BaseModel
from tracer.models.project import Project


class ModelChoices(models.TextChoices):
    TURING_LARGE = "turing_large", "Turing Large"
    TURING_SMALL = "turing_small", "Turing Small"
    PROTECT = "protect", "Protect"
    PROTECT_FLASH = "protect_flash", "Protect Flash"
    TURING_FLASH = "turing_flash", "Turing Flash"


class EvalOutputType(models.TextChoices):
    PASS_FAIL = "Pass/Fail", "Pass/Fail"
    SCORE = "score", "Score"
    CHOICES = "choices", "Choices"


class CustomEvalConfig(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    eval_template = models.ForeignKey(
        EvalTemplate,
        on_delete=models.CASCADE,
        related_name="custom_eval_configs",
        blank=False,
        null=False,
    )
    name = models.CharField(max_length=255, blank=True, null=True)
    config = models.JSONField(default=dict, blank=True, null=True)
    mapping = models.JSONField(default=dict, blank=True, null=True)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="custom_eval_configs"
    )
    filters = models.JSONField(default=dict, blank=True, null=True)
    error_localizer = models.BooleanField(default=False)
    kb_id = models.ForeignKey(
        KnowledgeBaseFile, on_delete=models.CASCADE, null=True, blank=True
    )
    model = models.CharField(max_length=255, blank=True, null=True)
    eval_group = models.ForeignKey(
        EvalGroup, on_delete=models.CASCADE, null=True, blank=True
    )
    pinned_version = models.ForeignKey(
        EvalTemplateVersion,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pinned_custom_eval_configs",
        help_text="Pin to a specific template version for runtime.",
    )

    def __str__(self):
        return f"Custom Eval Config {self.id}"

    def live_pinned_version(self):
        """The pinned template version this config runs, or None.

        A pin applies while it is live and belongs to this config's template,
        organization and workspace. A soft-deleted pin, a pin from another
        template, organization or workspace, a pin on a template the project
        cannot use, or any pin on a composite template (its children run from
        their own links) falls back to the template default.

        The version is read from the primary, so a deletion a replica has not
        applied yet cannot make the pin look live.
        """
        if not self.pinned_version_id:
            return None
        pinned = (
            EvalTemplateVersion.all_objects.using("default")
            .filter(id=self.pinned_version_id)
            .first()
        )
        if pinned is None or getattr(pinned, "deleted", False):
            return None
        if pinned.eval_template_id != self.eval_template_id:
            return None
        organization_id = self.project.organization_id
        if pinned.organization_id not in (None, organization_id):
            return None
        if self.eval_template.organization_id not in (None, organization_id):
            return None
        if self.eval_template.template_type == "composite":
            return None
        workspace_id = pinned.workspace_id
        if workspace_id is not None and workspace_id != self._project_workspace_id():
            return None
        return pinned

    def _project_workspace_id(self):
        """The project's workspace, or its organization's default one."""
        if self.project.workspace_id:
            return self.project.workspace_id
        return (
            Workspace.objects.filter(
                organization_id=self.project.organization_id,
                is_default=True,
                is_active=True,
            )
            .values_list("id", flat=True)
            .first()
        )

    class Meta:
        db_table = "tracer_custom_eval_config"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["name", "project"],
                condition=models.Q(deleted=False),
                name="unique_name_project_idx",
            )
        ]
        indexes = [
            models.Index(fields=["project", "created_at"]),
            models.Index(fields=["eval_template"]),
            models.Index(fields=["project", "name"]),
        ]


class InLineEvalStatus(models.TextChoices):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class InlineEval(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="inline_evals",
        null=True,
        blank=True,
    )
    span_id = models.CharField(max_length=255)
    custom_eval_name = models.CharField(max_length=255)
    evaluation = models.ForeignKey(
        Evaluation,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="inline_evals",
    )
    status = models.CharField(
        max_length=255,
        choices=InLineEvalStatus.choices,
        default=InLineEvalStatus.PENDING,
    )

    class Meta:
        indexes = [
            models.Index(fields=["organization"]),
            models.Index(fields=["span_id"]),
            models.Index(fields=["status", "span_id"]),
        ]
