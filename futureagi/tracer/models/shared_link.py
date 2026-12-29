import hashlib
import secrets
import uuid

from django.db import models
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


class ResourceType(models.TextChoices):
    TRACE = "trace", "Trace"
    DASHBOARD = "dashboard", "Dashboard"
    EVAL_RUN = "eval_run", "Eval Run"
    DATASET = "dataset", "Dataset"
    PROJECT = "project", "Project"
    CALL_EXECUTION = "call_execution", "Call Execution"
    ERROR_FEED_ISSUE = "error_feed_issue", "Error Feed Issue"
    SESSION = "session", "Session"


# Resource types whose bearer is issued once and stored only as a digest, and
# which are bound to the project they were authorized in (``trace_project_id``).
HASHED_RESOURCE_TYPES = (ResourceType.TRACE, ResourceType.SESSION)


class AccessType(models.TextChoices):
    PUBLIC = "public", "Anyone with the link"
    RESTRICTED = "restricted", "Only specific people"


def generate_share_token():
    return secrets.token_urlsafe(32)


class SharedLink(BaseModel):
    """
    A shareable link to any platform resource.
    Supports public (no auth) and restricted (email ACL) access.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # What is being shared
    resource_type = models.CharField(max_length=20, choices=ResourceType.choices)
    resource_id = models.CharField(max_length=255, db_index=True)

    # Non-trace resources retain their existing recoverable token contract.
    # Trace bearers are issued once and only their digest is persisted.
    token = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        default=generate_share_token,
        null=True,
        blank=True,
    )
    token_hash = models.CharField(
        max_length=64,
        unique=True,
        null=True,
        blank=True,
        editable=False,
    )
    # Nonsecret rotation counter: lets a client tell whether a bearer it holds
    # is still the current issuance without ever reading a secret back.
    token_revision = models.PositiveIntegerField(
        default=1, db_default=1, editable=False
    )
    # The project a trace link was authorized in at issuance. Trace ids are not
    # unique across projects (replays, imports), so resolution reads only this
    # exact project and trace pair. NULL for legacy links whose project could
    # not be established; those fail closed.
    trace_project_id = models.UUIDField(null=True, blank=True, editable=False)

    # Access mode
    access_type = models.CharField(
        max_length=16, choices=AccessType.choices, default=AccessType.RESTRICTED
    )

    # Creator and ownership
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="created_shared_links",
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="shared_links"
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="shared_links",
    )

    # Expiry (null = never)
    expires_at = models.DateTimeField(null=True, blank=True)

    # Revocation flag
    is_active = models.BooleanField(default=True)
    revoked_at = models.DateTimeField(null=True, blank=True, editable=False)

    def save(self, *args, **kwargs):
        # Methods name the types literally (== HASHED_RESOURCE_TYPES) so the
        # isolated source-method tests can load them with a stub namespace.
        trace_bearer = (
            self.token
            if self.resource_type in (ResourceType.TRACE, "session")
            else None
        )
        if trace_bearer:
            # Also cover direct model creation; never persist a trace bearer.
            self._issued_token = trace_bearer
            self.token_hash = hashlib.sha256(trace_bearer.encode()).hexdigest()
            self.token = None
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {
                    "token",
                    "token_hash",
                }
        super().save(*args, **kwargs)
        # Preserve the one-time issuance on the creating in-memory instance for
        # direct model callers. A database reload has token=None, and serializers
        # never read this field for traces (only explicit issuance context).
        if trace_bearer:
            self.token = trace_bearer

    def rotate_token(self) -> str:
        # Callers hold the row lock (select_for_update), so the revision read
        # with the row is current and the increment cannot be lost.
        self.token = generate_share_token()
        self.token_revision += 1
        # save() adds token_hash for hashed types and puts the raw bearer back
        # on this instance, so self.token is the new bearer for every type.
        self.save(update_fields=["token", "token_revision"])
        return self.token

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["resource_type", "resource_id"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    ~models.Q(resource_type=ResourceType.TRACE)
                    | (
                        models.Q(token__isnull=True)
                        & models.Q(token_hash__isnull=False)
                    )
                ),
                name="trace_share_hash_only",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(resource_type=ResourceType.SESSION)
                    | (
                        models.Q(token__isnull=True)
                        & models.Q(token_hash__isnull=False)
                    )
                ),
                name="session_share_hash_only",
            ),
        ]

    def __str__(self):
        return f"SharedLink({self.resource_type}:{self.resource_id[:8]}, {self.access_type})"

    @property
    def is_expired(self):
        if not self.expires_at:
            return False
        return timezone.now() > self.expires_at

    @property
    def is_accessible(self):
        return (
            self.is_active
            and not self.revoked_at
            and not self.is_expired
            and not self.deleted
        )

    @property
    def share_url_path(self):
        return (
            f"/shared/{self.token}"
            if self.token and self.resource_type not in (ResourceType.TRACE, "session")
            else None
        )


class SharedLinkAccess(BaseModel):
    """
    ACL entry for restricted shared links.
    Each row grants one email/user access to view the shared resource.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    shared_link = models.ForeignKey(
        SharedLink, on_delete=models.CASCADE, related_name="access_list"
    )

    # The person who has access
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="shared_link_access",
    )
    email = models.EmailField(db_index=True)

    # Who granted this access
    granted_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        related_name="granted_shared_access",
    )

    class Meta:
        unique_together = [["shared_link", "email"]]
        ordering = ("-created_at",)

    def __str__(self):
        return f"Access({self.email} → {self.shared_link_id})"
