import uuid

from django.db import models
from django.db.models import Q

from accounts.models.organization import Organization
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.base_model import BaseModel


def _is_stored_workspace_admin_pair(level, role) -> bool:
    return bool(level == Level.ADMIN and role == OrganizationRoles.WORKSPACE_ADMIN)


def org_admin_q(prefix: str = "") -> Q:
    """Filter for organization memberships at Admin or above, as
    ``OrganizationMembership.level_or_legacy`` reads them.

    ``prefix`` is the lookup path to the membership (for example
    ``"organization__user_memberships__"``). The filter has no negation, so
    through a multi-valued relation every condition applies to the same
    membership row.
    """

    def on_row(**lookups: object) -> Q:
        return Q(**{f"{prefix}{name}": value for name, value in lookups.items()})

    pair_role = OrganizationRoles.WORKSPACE_ADMIN
    not_pair_role = (
        on_row(role__lt=pair_role)
        | on_row(role__gt=pair_role)
        | on_row(role__isnull=True)
    )
    legacy_admin_roles = [
        role
        for role, level in Level.ORG_STRING_TO_LEVEL.items()
        if level >= Level.ADMIN
    ]
    return (
        on_row(level__gt=Level.ADMIN)
        | (on_row(level=Level.ADMIN) & not_pair_role)
        | on_row(level__isnull=True, role__in=legacy_admin_roles)
    )


class OrganizationMembership(BaseModel):
    """
    Model to handle users being members of multiple organizations.
    Each user can have different roles in different organizations.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # User and organization relationship
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="organization_memberships",
    )

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="user_memberships"
    )

    # Role in this specific organization (legacy — kept for backward compat)
    role = models.CharField(
        max_length=20,
        choices=OrganizationRoles.choices,
        default=OrganizationRoles.MEMBER,
    )

    # Integer level (new RBAC) — Owner=15, Admin=8, Member=3, Viewer=1
    level = models.PositiveSmallIntegerField(
        choices=Level.CHOICES,
        null=True,
        blank=True,
        help_text="Integer RBAC level. Null means legacy role string is authoritative.",
    )

    # Who invited this user to the organization
    invited_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="invited_organization_members",
    )

    # When they joined
    joined_at = models.DateTimeField(auto_now_add=True)

    # Whether this membership is active
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "accounts_organization_membership"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "organization"],
                condition=models.Q(deleted=False),
                name="unique_active_org_membership",
            ),
        ]

    def __str__(self):
        return f"{self.user.email} - {self.organization.name} ({self.role})"

    @property
    def level_or_legacy(self):
        """
        Return the integer level. If `level` is not yet backfilled,
        derive it from the legacy `role` string with the organization-scope
        mapping, so a workspace role string never reads as organization Admin.

        An older data migration (accounts 0015) stored level 8 on rows whose
        role is "workspace_admin". Such a row reads as Member here. This is a
        read-time correction only; the stored row is not changed. It covers
        that exact pair and nothing else: the migration wrote 8 for no other
        workspace role string and never wrote 15, so any other stored level
        was set later and is returned as written.

        User.organization_role does not tell a later grant apart: it is one
        value per account, also written when the account's role changes in
        another organization. ``org_admin_q`` is the same rule as a query
        filter.
        """
        if self.level is None:
            return Level.ORG_STRING_TO_LEVEL.get(self.role, 0)
        if _is_stored_workspace_admin_pair(self.level, self.role):
            return Level.ORG_STRING_TO_LEVEL[self.role]
        return self.level

    @property
    def effective_role(self):
        """
        Return the organization role string that matches ``level_or_legacy``.

        Once ``level`` is set, the role is named from ``level_or_legacy``, so
        role checks and level checks always agree: the ("workspace_admin", 8)
        pair the old data migration stored reads as Member here too. The
        stored ``role`` text is used only when ``level`` is not yet backfilled
        (or ``level_or_legacy`` has no role name).
        """
        if self.level is not None:
            role = Level.LEVEL_TO_ORG_STRING.get(self.level_or_legacy)
            if role is not None:
                return role
        return self.role

    def save(self, *args, **kwargs):
        # Ensure user is added to invited_organizations ManyToMany field
        if self.is_active and self.pk is None:  # New active membership
            # Add to user's invited_organizations when creating
            self.user.invited_organizations.add(self.organization)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        # Remove user from invited_organizations ManyToMany field
        self.user.invited_organizations.remove(self.organization)
        super().delete(*args, **kwargs)
