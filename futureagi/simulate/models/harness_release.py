"""Environment releases, suite releases, agent bindings and run manifests.

`api_contracts/harness/environment-releases.md`. Every row is content-addressed and insert-only:
the digest is the identity, computed by ALK for releases and by `canonical_digest` for bindings
and manifests. A release with no organization is a system release any organization may use.
"""

from __future__ import annotations

import uuid

from django.db import models
from django.db.models import Q

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


class ReleaseVisibility(models.TextChoices):
    """How far an environment release is shared. New scopes (for example cross-organization)
    extend this list; code that reads visibility goes through `PUBLISHED_VISIBILITIES`."""

    PRIVATE = "private", "Private"
    ORGANIZATION = "org", "Organization"


PUBLISHED_VISIBILITIES = (ReleaseVisibility.ORGANIZATION,)


class HarnessEnvironmentRelease(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="harness_environment_releases",
    )
    # The workspace a design or customization was built in. Its releases stay there; a release
    # with no workspace (a system release, or one registered outside any workspace) is
    # organization-wide.
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="harness_environment_releases",
    )
    digest = models.CharField(max_length=71)
    name = models.CharField(max_length=255)
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="extensions",
    )
    object_key = models.CharField(max_length=1024)
    manifest = models.JSONField()
    tools = models.JSONField(default=list)
    policy = models.JSONField(default=dict)
    # Who may see and install this release beyond its author. Only organization-owned
    # releases are ever published; system releases keep the default and never change.
    visibility = models.CharField(
        max_length=16,
        choices=ReleaseVisibility.choices,
        default=ReleaseVisibility.PRIVATE,
        db_default=ReleaseVisibility.PRIVATE,
    )
    published_at = models.DateTimeField(null=True, blank=True)
    published_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="published_environment_releases",
    )

    class Meta:
        db_table = "simulate_harness_environment_release"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "digest"], name="harness_env_release_org_digest"
            ),
            models.UniqueConstraint(
                fields=["digest"],
                condition=Q(organization__isnull=True),
                name="harness_env_release_system_digest",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} {self.digest[:19]}"


class HarnessSuiteRelease(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="harness_suite_releases",
    )
    # As `HarnessEnvironmentRelease.workspace`.
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="harness_suite_releases",
    )
    digest = models.CharField(max_length=71)
    name = models.CharField(max_length=255)
    environment = models.ForeignKey(
        HarnessEnvironmentRelease, on_delete=models.PROTECT, related_name="suites"
    )
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="derived"
    )
    object_key = models.CharField(max_length=1024)
    manifest = models.JSONField()
    # The scenario records the platform creates for a composition (`provision.json`).
    personas = models.JSONField(default=list)
    # A ready (system, root) suite's fixed train/test split, scenario key to split: its
    # `splits.json`, or for one sealed before ALK wrote that file, what the rule decides
    # for it. Read once, then kept, so every organization's lock gets the same split.
    splits = models.JSONField(null=True, blank=True)

    class Meta:
        db_table = "simulate_harness_suite_release"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "digest"],
                name="harness_suite_release_org_digest",
            ),
            models.UniqueConstraint(
                fields=["digest"],
                condition=Q(organization__isnull=True),
                name="harness_suite_release_system_digest",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} {self.digest[:19]}"


class HarnessAgentBinding(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="harness_agent_bindings"
    )
    digest = models.CharField(max_length=71)
    agent_version = models.ForeignKey(
        "simulate.AgentVersion",
        on_delete=models.PROTECT,
        related_name="harness_bindings",
    )
    environment = models.ForeignKey(
        HarnessEnvironmentRelease, on_delete=models.PROTECT, related_name="bindings"
    )
    mode = models.CharField(max_length=32)
    document = models.JSONField()

    class Meta:
        db_table = "simulate_harness_agent_binding"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "digest"], name="harness_binding_org_digest"
            )
        ]


class HostedAgentSpec(BaseModel):
    """Our own agent's spec (`fi.alk.harness.hosted_agent.AgentSpec`: name, instructions, model)
    for one agent version: what its runs execute, and whose digest its binding pins. Kept apart
    from `configuration_snapshot`, which describes provider agents and is rebuilt from that
    schema."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent_version = models.OneToOneField(
        "simulate.AgentVersion",
        on_delete=models.CASCADE,
        related_name="hosted_agent_spec",
    )
    digest = models.CharField(max_length=71)
    document = models.JSONField()

    class Meta:
        db_table = "simulate_hosted_agent_spec"


class HarnessRunManifest(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="harness_run_manifests"
    )
    digest = models.CharField(max_length=71)
    document = models.JSONField()
    job = models.OneToOneField(
        "simulate.HostedHarnessJob",
        on_delete=models.PROTECT,
        related_name="run_manifest",
    )

    class Meta:
        db_table = "simulate_harness_run_manifest"
        indexes = [models.Index(fields=["organization", "digest"])]


class HarnessDesignDocument(BaseModel):
    """A document a person uploaded for an environment design (contract §7.9): a product list, a
    policy, a schedule. Stored once under `harness-design-documents/<organization>/` and parsed
    only inside the sandbox of a design job that lists it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="harness_design_documents"
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="harness_design_documents",
    )
    uploaded_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="harness_design_documents",
    )
    name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField()
    object_key = models.CharField(max_length=1024)

    class Meta:
        db_table = "simulate_harness_design_document"
        ordering = ("-created_at",)


class HarnessReleaseLock(BaseModel):
    """Verified catalogue release pair and its immutable task/split/scorer snapshot.

    Kept separate from workspace locks: publishing a benchmark never creates a
    private job, agent, credentials or default pointers in any tenant.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    suite = models.OneToOneField(
        HarnessSuiteRelease, on_delete=models.PROTECT, related_name="release_lock"
    )
    digest = models.CharField(max_length=71, unique=True)
    document = models.JSONField()
    locked_at = models.DateTimeField()

    class Meta:
        db_table = "simulate_harness_release_lock"


class HarnessCatalogueExternalEntry(BaseModel):
    """An external OpenReward or GitHub environment link added by an organization to its
    environment catalogue. Stored as discovered and unsupported until a tested adapter exists."""

    class SourceHost(models.TextChoices):
        OPENREWARD = "openreward", "OpenReward"
        GITHUB = "github", "GitHub"

    class SupportStatus(models.TextChoices):
        READY_TO_RUN = "ready_to_run", "Ready to run"
        CHECKS_PENDING = "checks_pending", "Checks pending"
        DISCOVERED_UNSUPPORTED = "discovered_unsupported", "Discovered · Unsupported"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="harness_catalogue_external_entries",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="harness_catalogue_external_entries",
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="harness_catalogue_external_entries",
    )
    entry_key = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    source_host = models.CharField(max_length=32, choices=SourceHost.choices)
    source_url = models.URLField(max_length=1024)
    canonical_url = models.CharField(max_length=1024)
    support_status = models.CharField(
        max_length=32,
        choices=SupportStatus.choices,
        default=SupportStatus.DISCOVERED_UNSUPPORTED,
    )

    class Meta:
        db_table = "simulate_harness_catalogue_external_entry"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "workspace", "canonical_url"],
                condition=Q(deleted=False, workspace__isnull=False),
                name="harness_cat_ext_org_ws_url",
            ),
            models.UniqueConstraint(
                fields=["organization", "canonical_url"],
                condition=Q(deleted=False, workspace__isnull=True),
                name="harness_cat_ext_org_default_url",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "workspace", "deleted"],
                name="harness_cat_ext_org_ws_idx",
            ),
            models.Index(
                fields=["organization", "entry_key"],
                name="harness_cat_ext_org_key_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.source_host})"


class HarnessCatalogueInterest(BaseModel):
    """Per-user demand signal for a catalogue environment (e.g. requesting adapter support).

    Intentionally scoped to ``(organization, user, entry_key)`` rather than workspace so
    organization-wide demand for an environment is aggregated across workspaces and each
    member is counted once per environment.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="harness_catalogue_interests",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="harness_catalogue_interests",
    )
    entry_key = models.CharField(max_length=255)

    class Meta:
        db_table = "simulate_harness_catalogue_interest"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user", "entry_key"],
                condition=Q(deleted=False),
                name="harness_cat_interest_org_user_entry",
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "entry_key", "deleted"],
                name="harness_cat_int_org_key_idx",
            )
        ]

    def __str__(self) -> str:
        return f"{self.entry_key} ({self.user_id})"
