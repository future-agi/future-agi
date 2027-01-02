"""Environment Hub registry models over sealed environment and suite releases."""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from omega_hub import semver
from tfc.utils.base_model import BaseModel


class EnvHubVisibility(models.TextChoices):
    PUBLIC = "public", "Public"
    PRIVATE = "private", "Private"


class EnvHubEntryStatus(models.TextChoices):
    LISTED = "listed", "Listed"
    UNLISTED = "unlisted", "Unlisted"
    QUARANTINED = "quarantined", "Quarantined"
    REMOVED = "removed", "Removed"


class EnvHubPackaging(models.TextChoices):
    PYTHON_WHEEL = "python_wheel", "Python wheel"
    BUNDLE_V2 = "bundle_v2", "Bundle V2"
    HARBOR = "harbor", "Harbor"
    CORPUS = "corpus", "Corpus"
    RELEASE_PAIR = "release_pair", "Sealed release pair"


class EnvHubCertification(models.TextChoices):
    NONE = "none", "None"
    PENDING = "pending", "Pending"
    CERTIFYING = "certifying", "Certifying"
    CERTIFIED = "certified", "Certified"
    REJECTED = "rejected", "Rejected"


class EnvHubReviewStatus(models.TextChoices):
    NONE = "none", "None"
    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


class EnvHubAnswerExposure(models.TextChoices):
    WITHHELD = "withheld", "Held-out answers are only on the platform"
    PUBLIC_UPSTREAM = "public_upstream", "Answers are public upstream"


class UnknownLicenseSpdx(models.TextChoices):
    EMPTY = "", "Empty"
    UNVERIFIED = "UNVERIFIED", "Unverified"
    NOASSERTION = "NOASSERTION", "No assertion"


class EnvHubReplayOutcome(models.TextChoices):
    COMPLETE = "complete", "Complete"
    STEP_LIMIT = "step_limit", "Step limit"
    GRADING_ERROR = "grading_error", "Grading error"
    CANCELLED = "cancelled", "Cancelled"


class EnvHubEntry(BaseModel):
    Visibility = EnvHubVisibility
    Status = EnvHubEntryStatus

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    publisher = models.ForeignKey(
        "omega_hub.Publisher", on_delete=models.PROTECT, related_name="+"
    )
    name = models.CharField(max_length=40)
    visibility = models.CharField(max_length=8, choices=Visibility.choices)
    # Named owner_org/owner_workspace instead of organization/workspace so BaseModel
    # and signals never bind public entries to the request's active tenant.
    owner_org = models.ForeignKey(
        "accounts.Organization",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    owner_workspace = models.ForeignKey(
        "accounts.Workspace",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    title = models.CharField(max_length=120)
    summary = models.CharField(max_length=280, blank=True, default="")
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.LISTED
    )
    latest_version = models.ForeignKey(
        "simulate.EnvHubVersion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_env_hub_entry"
        constraints = [
            models.UniqueConstraint(
                fields=["publisher", "name"], name="uniq_envhub_entry_ref"
            ),
            models.CheckConstraint(
                name="envhub_entry_owner_iff_private",
                condition=(
                    Q(
                        visibility=EnvHubVisibility.PRIVATE.value,
                        owner_org__isnull=False,
                    )
                    | Q(
                        visibility=EnvHubVisibility.PUBLIC.value,
                        owner_org__isnull=True,
                        owner_workspace__isnull=True,
                    )
                ),
            ),
        ]
        indexes = [
            models.Index(
                fields=["visibility", "status"], name="idx_envhub_entry_vis_status"
            ),
            models.Index(
                fields=["owner_org", "status"], name="idx_envhub_entry_org_status"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.publisher_id}/{self.name}"


class EnvHubVersion(BaseModel):
    Packaging = EnvHubPackaging
    Certification = EnvHubCertification
    ReviewStatus = EnvHubReviewStatus
    AnswerExposure = EnvHubAnswerExposure

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entry = models.ForeignKey(
        EnvHubEntry, on_delete=models.CASCADE, related_name="versions"
    )
    version = models.CharField(max_length=32)
    semver_key = models.CharField(max_length=32)
    package_digest = models.CharField(max_length=71, blank=True, default="")
    archive_sha256 = models.CharField(max_length=71, blank=True, default="")
    packaging_kind = models.CharField(max_length=16, choices=Packaging.choices)
    runtime_kind = models.CharField(max_length=48)
    parent_version = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="forks"
    )

    license_spdx = models.CharField(max_length=64)
    license_notice = models.TextField(blank=True, default="")
    data_licenses = models.JSONField(default=list, blank=True)
    commercial_safe = models.BooleanField()
    byo_only = models.BooleanField(default=False)

    domain = models.CharField(max_length=32)
    modalities = models.JSONField(default=list)
    task_count = models.PositiveBigIntegerField(null=True, blank=True)
    split_counts = models.JSONField(default=dict, blank=True)

    certification_status = models.CharField(
        max_length=16, choices=Certification.choices, default=Certification.NONE
    )
    certification_report = models.JSONField(null=True, blank=True)
    certification_job = models.ForeignKey(
        "simulate.HostedHarnessJob",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    answer_exposure = models.CharField(max_length=16, choices=AnswerExposure.choices)
    withheld_globs = models.JSONField(default=list, blank=True)
    preview = models.JSONField(default=dict, blank=True)

    # SET_NULL with digests retained so deleting an owning organization's releases
    # does not block deletion or erase content identity.
    environment_release = models.ForeignKey(
        "simulate.HarnessEnvironmentRelease",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    suite_release = models.ForeignKey(
        "simulate.HarnessSuiteRelease",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    public_suite_release = models.ForeignKey(
        "simulate.HarnessSuiteRelease",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    environment_digest = models.CharField(max_length=71, blank=True, default="")
    suite_digest = models.CharField(max_length=71, blank=True, default="")
    object_key = models.CharField(max_length=1024, blank=True, default="")

    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    review_status = models.CharField(
        max_length=16,
        choices=ReviewStatus.choices,
        default=ReviewStatus.NONE,
        db_default=ReviewStatus.NONE.value,
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True, default="", db_default="")
    certified_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    yanked_at = models.DateTimeField(null=True, blank=True)
    yanked_reason = models.CharField(max_length=280, blank=True, default="")

    class Meta:
        db_table = "simulate_env_hub_version"
        constraints = [
            models.UniqueConstraint(
                fields=["entry", "version"], name="uniq_envhub_version"
            ),
            models.CheckConstraint(
                name="envhub_version_strict_semver",
                condition=Q(version__regex=semver.SQL_REGEX),
            ),
            models.CheckConstraint(
                name="envhub_version_license_known",
                condition=~Q(license_spdx__in=UnknownLicenseSpdx.values),
            ),
            models.CheckConstraint(
                name="envhub_version_byo_has_no_bytes",
                condition=Q(byo_only=False) | Q(commercial_safe=False, object_key=""),
            ),
            models.CheckConstraint(
                name="envhub_version_certified_digests",
                condition=(
                    ~Q(certification_status=EnvHubCertification.CERTIFIED.value)
                    | (
                        Q(certified_at__isnull=False)
                        & ~Q(environment_digest="")
                        & ~Q(suite_digest="")
                    )
                ),
            ),
            models.CheckConstraint(
                name="envhub_version_object_key_requires_package_digest",
                condition=Q(object_key="") | ~Q(package_digest=""),
            ),
        ]
        indexes = [
            models.Index(
                fields=["entry", "-semver_key"], name="idx_envhub_version_entry"
            ),
            models.Index(fields=["suite_digest"], name="idx_envhub_version_suite"),
        ]

    def __str__(self) -> str:
        return f"{self.entry_id}@{self.version}"


class EnvHubEvalCard(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(
        EnvHubVersion, on_delete=models.CASCADE, related_name="eval_cards"
    )
    evaluation = models.ForeignKey(
        "simulate.RlEvaluation",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    baseline = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="comparisons",
    )
    model_label = models.CharField(max_length=255)
    mean = models.FloatField(null=True, blank=True)
    ci95_low = models.FloatField(null=True, blank=True)
    ci95_high = models.FloatField(null=True, blank=True)
    delta = models.FloatField(null=True, blank=True)
    delta_low = models.FloatField(null=True, blank=True)
    delta_high = models.FloatField(null=True, blank=True)
    graded = models.PositiveIntegerField(default=0)
    planned = models.PositiveIntegerField(default=0)
    document = models.JSONField(default=dict, blank=True)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    published_at = models.DateTimeField(null=True, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_env_hub_eval_card"
        indexes = [
            models.Index(
                fields=["version", "-published_at"],
                name="idx_envhub_evalcard_ver_pub",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.version_id}:{self.model_label}"


class EnvHubReplay(BaseModel):
    Outcome = EnvHubReplayOutcome

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(
        EnvHubVersion, on_delete=models.CASCADE, related_name="replays"
    )
    session = models.ForeignKey(
        "simulate.RlSession",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    task_id = models.CharField(max_length=255)
    outcome = models.CharField(max_length=32, choices=Outcome.choices)
    # Nullable: an ungraded session has reward=None, never 0.0.
    reward = models.FloatField(null=True, blank=True)
    document = models.JSONField(default=dict, blank=True)
    media_key = models.CharField(max_length=1024, blank=True, default="")
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    published_at = models.DateTimeField(null=True, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_env_hub_replay"
        indexes = [
            models.Index(
                fields=["version", "-published_at"],
                name="idx_envhub_replay_ver_pub",
            ),
            models.Index(
                fields=["version", "task_id"],
                name="idx_envhub_replay_ver_task",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.version_id}:{self.task_id}"
