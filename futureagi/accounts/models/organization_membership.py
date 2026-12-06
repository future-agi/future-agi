import uuid

from django.db import models
from django.db.models import F, Q

from accounts.models.organization import Organization
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.base_model import BaseModel


# The legacy role names an Owner could set through the organization role update
# before it also wrote the role on the membership. Such an update stored level 8
# on the membership and the role name on User.organization_role only.
_ROLES_SET_WITH_LEVEL_ONLY = (OrganizationRoles.ADMIN, OrganizationRoles.OWNER)


def _is_stored_workspace_admin_pair(level, role) -> bool:
    return level == Level.ADMIN and role == OrganizationRoles.WORKSPACE_ADMIN


def org_admin_q(prefix: str = "", organization_ref=None) -> Q:
    """Filter for organization memberships at Admin or above, as
    ``OrganizationMembership.level_or_legacy`` reads them.

    ``prefix`` is the lookup path to the membership (for example
    ``"organization__user_memberships__"``); ``organization_ref`` is an
    expression for the membership's organization id in the queried model
    (default ``F("organization_id")``, which also holds from a workspace,
    whose memberships are reached through its organization). The filter has
    no negation, so through a multi-valued relation every condition applies
    to the same membership row.
    """
    if organization_ref is None:
        organization_ref = F("organization_id")

    def on_row(**lookups):
        return Q(**{f"{prefix}{name}": value for name, value in lookups.items()})

    pair_role = OrganizationRoles.WORKSPACE_ADMIN
    not_pair_role = (
        on_row(role__lt=pair_role)
        | on_row(role__gt=pair_role)
        | on_row(role__isnull=True)
    )
    set_with_level_only = on_row(
        user__organization_role__in=list(_ROLES_SET_WITH_LEVEL_ONLY),
        user__organization_id=organization_ref,
    )
    legacy_admin_roles = [
        role
        for role, level in Level.ORG_STRING_TO_LEVEL.items()
        if level >= Level.ADMIN
    ]
    return (
        on_row(level__gt=Level.ADMIN)
        | (on_row(level=Level.ADMIN) & (not_pair_role | set_with_level_only))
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

        The organization role update used to write only the level on the
        membership, and the role name on User.organization_role. A pair row
        whose account holds Admin or Owner there, for this same organization,
        was set to Admin by an Owner and keeps Admin. ``org_admin_q`` is the
        same rule as a query filter.
        """
        if self.level is None:
            return Level.ORG_STRING_TO_LEVEL.get(self.role, 0)
        if (
            _is_stored_workspace_admin_pair(self.level, self.role)
            and not self._set_to_admin_through_legacy_role()
        ):
            return Level.ORG_STRING_TO_LEVEL[self.role]
        return self.level

    def _set_to_admin_through_legacy_role(self) -> bool:
        user = self.user
        return (
            user.organization_id == self.organization_id
            and user.organization_role in _ROLES_SET_WITH_LEVEL_ONLY
        )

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
