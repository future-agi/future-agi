"""Workspace-owned skills, immutable versions and mutable authoring state."""

import uuid

from django.conf import settings
from django.db import models

from tfc.utils.base_model import BaseModel


def default_protected_labels():
    """New identities opt into protection; migration preserves legacy policy."""
    return ["production"]


class HubSkill(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization", on_delete=models.CASCADE, related_name="hub_skills"
    )
    workspace = models.ForeignKey(
        "accounts.Workspace", on_delete=models.CASCADE, related_name="hub_skills"
    )

    class Kind(models.TextChoices):
        SKILL = "skill"
        AGENT_CONTEXT = "agent_context"

    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.SKILL)
    metadata_revision = models.PositiveBigIntegerField(default=0)
    security_revision = models.PositiveBigIntegerField(default=0)
    name = models.CharField(max_length=64)
    description = models.CharField(max_length=1024)
    tags = models.JSONField(default=list)
    latest_version_number = models.PositiveIntegerField(default=0)
    protected_label_names = models.JSONField(default=default_protected_labels)
    release_revision = models.PositiveBigIntegerField(default=0)
    source = models.JSONField(default=dict)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skills_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skills_updated",
    )

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "name"],
                condition=models.Q(deleted=False),
                name="uniq_hub_skill_ws_name_live",
            )
        ]
        indexes = [
            models.Index(
                fields=["workspace", "updated_at"], name="hub_skill_ws_updated_idx"
            ),
            models.Index(
                fields=["organization", "workspace", "deleted"],
                name="hub_skill_org_ws_deleted_idx",
            ),
        ]


class HubSkillVersion(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    skill = models.ForeignKey(
        HubSkill, on_delete=models.CASCADE, related_name="versions"
    )
    number = models.PositiveIntegerField()
    digest = models.CharField(max_length=71)
    note = models.TextField(max_length=2000, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skill_versions",
    )
    created_by_api_key = models.ForeignKey(
        "accounts.OrgApiKey",
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skill_versions",
    )
    file_count = models.PositiveIntegerField()
    total_bytes = models.PositiveIntegerField()
    frontmatter = models.JSONField()
    checks = models.JSONField()
    parent_number = models.PositiveIntegerField(null=True)
    origin_number = models.PositiveIntegerField(null=True)
    source = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["skill", "number"], name="uniq_hub_skill_version_number"
            )
        ]
        indexes = [
            models.Index(
                fields=["skill", "-number"], name="hub_skill_version_number_idx"
            )
        ]


class HubSkillBlob(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="hub_skill_blobs",
    )
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveIntegerField()
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "sha256"], name="uniq_hub_skill_blob_org_sha"
            )
        ]


class HubSkillFile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(
        HubSkillVersion, on_delete=models.CASCADE, related_name="files"
    )
    path = models.CharField(max_length=255)
    blob = models.ForeignKey(
        HubSkillBlob, on_delete=models.PROTECT, related_name="files"
    )
    size_bytes = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    token_estimate = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["version", "path"], name="uniq_hub_skill_file_path"
            )
        ]


class HubSkillLabel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    skill = models.ForeignKey(HubSkill, on_delete=models.CASCADE, related_name="labels")
    name = models.CharField(max_length=40)
    version = models.ForeignKey(
        HubSkillVersion, on_delete=models.PROTECT, related_name="labels"
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skill_labels",
    )
    updated_by_api_key = models.ForeignKey(
        "accounts.OrgApiKey",
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skill_labels",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["skill", "name"], name="uniq_hub_skill_label"
            )
        ]


class HubSkillLabelEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    skill = models.ForeignKey(
        HubSkill, on_delete=models.CASCADE, related_name="label_events"
    )
    label = models.CharField(max_length=40)
    from_version = models.PositiveIntegerField(null=True)
    to_version = models.PositiveIntegerField(null=True)
    release_revision = models.PositiveBigIntegerField(null=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skill_label_events",
    )
    actor_api_key = models.ForeignKey(
        "accounts.OrgApiKey",
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skill_label_events",
    )
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["skill", "-created_at"], name="hub_skill_label_event_time_idx"
            )
        ]


class HubSkillLabelConsequence(models.Model):
    """What happened after one label move, recorded once from runtime evidence.

    A null outcome means the move is still being watched (or its reads failed);
    a settled outcome is never rewritten.
    """

    class Outcome(models.TextChoices):
        REGRESSED = "regressed"
        HELD = "held"
        INSUFFICIENT_EVIDENCE = "insufficient_evidence"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="hub_skill_label_consequences",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        related_name="hub_skill_label_consequences",
    )
    label_event = models.OneToOneField(
        HubSkillLabelEvent, on_delete=models.CASCADE, related_name="consequence"
    )
    outcome = models.CharField(
        max_length=24, choices=Outcome.choices, null=True, blank=True
    )
    verdict = models.CharField(max_length=24, blank=True)
    window_hours = models.PositiveSmallIntegerField()
    window_complete = models.BooleanField(default=False)
    trigger = models.JSONField(null=True, blank=True)
    evidence = models.JSONField(default=dict)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=64, blank=True)
    abandoned_at = models.DateTimeField(null=True, blank=True)
    evaluated_at = models.DateTimeField(null=True, blank=True)
    # A project scan that needs more than one tick: the clock it is pinned to,
    # the last project id read and the combined counts so far (metric names
    # and agent numbers only). Empty when no scan is in progress. Never shown.
    scan = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["outcome", "next_attempt_at"],
                name="hub_skill_consequence_due_idx",
            )
        ]


class LiveDraftManager(models.Manager["HubSkillDraft"]):
    """Hide revision tombstones from ordinary draft readers and relations."""

    def get_queryset(self) -> "models.QuerySet[HubSkillDraft]":
        return super().get_queryset().filter(discarded_at__isnull=True)


class HubSkillDraft(models.Model):
    objects = LiveDraftManager()
    all_objects = models.Manager()

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    skill = models.ForeignKey(HubSkill, on_delete=models.CASCADE, related_name="drafts")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="hub_skill_drafts",
    )
    base_version = models.PositiveIntegerField(null=True)
    expected_head_version = models.PositiveIntegerField(null=True)
    head_review_fingerprint = models.CharField(max_length=71, blank=True, default="")
    context_spec = models.JSONField(default=dict)
    resolved_lock = models.JSONField(default=dict)
    files = models.JSONField(default=list)
    source = models.JSONField(default=dict)
    note = models.TextField(blank=True)
    revision = models.PositiveIntegerField(default=1)
    discarded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["skill", "user"], name="uniq_hub_skill_draft_user"
            )
        ]


class HubSkillUsageDaily(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    skill = models.ForeignKey(
        HubSkill, on_delete=models.CASCADE, related_name="usage_days"
    )
    version = models.ForeignKey(
        HubSkillVersion, on_delete=models.CASCADE, related_name="usage_days"
    )
    day = models.DateField()
    channel = models.CharField(
        max_length=16,
        choices=[
            ("api", "api"),
            ("download", "download"),
            ("mcp", "mcp"),
            ("sdk", "sdk"),
        ],
    )
    consumer_key = models.CharField(max_length=80)
    consumer_label = models.CharField(max_length=200)
    sdk_version = models.CharField(max_length=32, null=True)
    sdk_language = models.CharField(
        max_length=10,
        null=True,
        choices=[("python", "python"), ("typescript", "typescript")],
    )
    tracing_mode = models.CharField(
        # load_only is nine characters; an eight-character column rejects it.
        max_length=9,
        null=True,
        choices=[
            ("on", "on"),
            ("load_only", "load_only"),
            ("off", "off"),
            ("no_otel", "no_otel"),
        ],
    )
    count = models.PositiveIntegerField()
    last_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["version", "day", "channel", "consumer_key"],
                name="uniq_hub_skill_usage_day",
            )
        ]
        indexes = [
            models.Index(fields=["skill", "day"], name="hub_skill_usage_day_idx")
        ]
