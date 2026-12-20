import uuid

from django.db import models

from accounts.models.organization import Organization
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles, RoleMapping
from tfc.utils.base_model import BaseModel

_WORKSPACE_ROLE_TEXTS = frozenset(
    {
        OrganizationRoles.WORKSPACE_ADMIN.value,
        OrganizationRoles.WORKSPACE_MEMBER.value,
        OrganizationRoles.WORKSPACE_VIEWER.value,
    }
)


def seat_text_level(role):
    """The workspace level a seat's role text names. An organization role names
    the workspace role it maps to; text that names no role, or none, reads
    Workspace Viewer, so an unknown role never ranks above it."""
    text = Level.normalize_ws_role(role)
    if text not in _WORKSPACE_ROLE_TEXTS:
        text = RoleMapping.ORG_TO_WORKSPACE_MAP.get(text)
        if text is None:
            return Level.WORKSPACE_VIEWER
    return Level.STRING_TO_LEVEL[text]


def effective_seat_level(seat):
    """A seat's rank: the lowest of its stored level (or legacy text), the
    level its role text names and Workspace Admin. 0 when there is no seat.

    A seat lowered by rewriting only its role text keeps an older stored
    level; it never ranks above what the text now says."""
    if seat is None:
        return 0
    return min(seat.level_or_legacy, seat_text_level(seat.role), Level.WORKSPACE_ADMIN)


# Role texts of a Workspace Admin seat: the role value and its legacy label.
WORKSPACE_ADMIN_TEXTS = frozenset(
    {OrganizationRoles.WORKSPACE_ADMIN.value, "Workspace Admin"}
)


def seat_admits_workspace_admin(seat):
    """The seat makes its holder a Workspace Admin: it holds a Workspace Admin
    role text and ranks at Workspace Admin. A seat holding an organization
    role text ("Owner", "Admin") ranks as one, but is not a Workspace Admin
    seat."""
    return (
        seat is not None
        and seat.role in WORKSPACE_ADMIN_TEXTS
        and effective_seat_level(seat) >= Level.WORKSPACE_ADMIN
    )


def admitted_seat_level(seat) -> int:
    """Workspace level a seat admits its holder at under the strict Workspace
    Admin rule. A seat carrying an organization role text ("Owner", "Admin")
    cannot admit its holder as Workspace Admin and is capped at
    WORKSPACE_MEMBER."""
    level = int(effective_seat_level(seat))
    if level >= Level.WORKSPACE_ADMIN and not seat_admits_workspace_admin(seat):
        return Level.WORKSPACE_MEMBER
    return level


class Workspace(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    display_name = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="workspaces"
    )
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(default=False)
    allow_production_scenarios = models.BooleanField(default=True, db_default=True)
    # Deleting the account that created a workspace keeps the workspace and
    # everyone's memberships in it; only this link is cleared.
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_workspaces",
    )

    class Meta:
        unique_together = [["organization", "name"]]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "is_default"],
                condition=models.Q(is_default=True),
                name="unique_default_workspace_per_org",
            )
        ]

    def __str__(self):
        return f"{self.organization.name} - {self.name}"

    def save(self, *args, **kwargs):
        # If display_name is not provided, default to the value of name
        if not self.display_name:
            self.display_name = self.name
        super().save(*args, **kwargs)


class WorkspaceMembership(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace, on_delete=models.CASCADE, related_name="memberships"
    )
    user = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="workspace_memberships"
    )
    role = models.CharField(
        max_length=20,
        choices=OrganizationRoles.choices,
        default=OrganizationRoles.WORKSPACE_MEMBER,
    )

    # Integer level (new RBAC) — Workspace Admin=8, Member=3, Viewer=1
    level = models.PositiveSmallIntegerField(
        choices=Level.WORKSPACE_CHOICES,
        null=True,
        blank=True,
        help_text="Integer RBAC level. Null means legacy role string is authoritative.",
    )

    # Link to the org membership — CASCADE ensures no orphan ws memberships
    organization_membership = models.ForeignKey(
        "accounts.OrganizationMembership",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="workspace_memberships",
        help_text="Nullable during transition; backfill migration will populate.",
    )

    # Who granted this workspace access
    granted_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="granted_workspace_memberships",
    )
    granted_at = models.DateTimeField(auto_now_add=True, null=True)

    # Removing the inviter keeps the membership, like ``granted_by``.
    invited_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invited_workspace_members",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = [["workspace", "user"]]

    def __str__(self):
        return f"{self.user.email} - {self.workspace.name} ({self.role})"

    @property
    def level_or_legacy(self):
        """
        Return the integer level. If `level` is not yet backfilled,
        derive it from the legacy `role` string.
        """
        if self.level is not None:
            return self.level
        return Level.STRING_TO_LEVEL.get(self.role, Level.WORKSPACE_VIEWER)

    @property
    def effective_level(self):
        """The level this seat ranks and admits at; see effective_seat_level."""
        return effective_seat_level(self)
