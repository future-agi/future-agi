import uuid
from datetime import timedelta

from django.db import models, transaction
from django.utils import timezone

from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.utils.base_model import BaseModel


class InviteStatus:
    PENDING = "Pending"
    ACCEPTED = "Accepted"
    CANCELLED = "Cancelled"
    EXPIRED = "Expired"


class OrganizationInvite(BaseModel):
    """
    Invite to an organization.

    Status field tracks the invite lifecycle:
    - Pending: invite is active and awaiting acceptance
    - Accepted: user accepted the invite
    - Cancelled: admin cancelled the invite
    - Expired: derived — pending invite past INVITE_VALIDITY_DAYS
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="invites",
    )

    target_email = models.EmailField(db_index=True)

    # Integer org-level being offered (Owner=15, Admin=8, Member=3, Viewer=1)
    level = models.PositiveSmallIntegerField(choices=Level.CHOICES)

    # Workspace access to grant on accept: [{workspace_id: <uuid>, level: <int>}]
    workspace_access = models.JSONField(default=list, blank=True)

    invited_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        related_name="sent_invites",
    )

    status = models.CharField(
        max_length=16,
        default=InviteStatus.PENDING,
        db_index=True,
    )

    message = models.TextField(blank=True, default="")

    # The account that accepted this invite. Set by every path that marks an
    # invite accepted; null for an invite accepted before this field existed,
    # and once that account is deleted. ``target_email`` names only an address,
    # which a later account may reuse.
    accepted_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "accounts_organization_invite"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "target_email"],
                condition=models.Q(status="Pending"),
                name="unique_pending_invite_per_org_email",
            ),
        ]

    def __str__(self):
        return f"Invite {self.target_email} → {self.organization.name} (level={self.level})"

    # ------------------------------------------------------------------
    # Derived state
    # ------------------------------------------------------------------

    @property
    def is_expired(self):
        if self.status != InviteStatus.PENDING:
            return False
        return timezone.now() > self.created_at + timedelta(days=INVITE_VALIDITY_DAYS)

    @property
    def effective_status(self):
        """Return status, upgrading Pending → Expired if past validity window."""
        if self.status == InviteStatus.PENDING and self.is_expired:
            return InviteStatus.EXPIRED
        return self.status

    # ------------------------------------------------------------------
    # Accept flow
    # ------------------------------------------------------------------

    def accept(self, user):
        """
        Atomically:
        1. Create OrganizationMembership (with integer level).
        2. Create WorkspaceMembership for each entry in workspace_access.
        3. Mark this invite as accepted.

        Raises ValueError if the invite is expired or not pending.
        """
        if self.status != InviteStatus.PENDING:
            raise ValueError("This invite is no longer pending.")
        if self.is_expired:
            raise ValueError("This invite has expired.")

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import Workspace, WorkspaceMembership

        with transaction.atomic():
            # Read the invite again under a lock, so a workspace seat recorded
            # on it after this object was loaded is granted too, and a second
            # accept waits and then finds it no longer pending. The
            # membership rows and then the workspace rows are locked first,
            # in the order the workspace invite, add and role paths take
            # them, so those paths and this one cannot deadlock.
            list(
                OrganizationMembership.all_objects.select_for_update().filter(
                    user=user, organization=self.organization
                )
            )
            list(
                WorkspaceMembership._base_manager.select_for_update(of=("self",))
                .filter(user=user, workspace__organization=self.organization)
                .order_by("pk")
            )
            current = type(self)._base_manager.select_for_update().get(pk=self.pk)
            if current.status != InviteStatus.PENDING:
                raise ValueError("This invite is no longer pending.")
            self.level = current.level
            self.workspace_access = current.workspace_access
            # The inviter is stamped from the same read: a role change since
            # this object was loaded may have named another one.
            self.invited_by_id = current.invited_by_id

            # 1. Create or update org membership
            # Use all_objects to include soft-deleted rows — BaseModel.delete()
            # only sets deleted=True, leaving the DB row and unique constraint
            # intact, which would cause IntegrityError with objects manager.
            org_membership, created = (
                OrganizationMembership.all_objects.update_or_create(
                    user=user,
                    organization=self.organization,
                    defaults={
                        "level": self.level,
                        "role": Level.to_org_string(self.level),
                        "invited_by": self.invited_by,
                        "is_active": True,
                        "deleted": False,
                        "deleted_at": None,
                    },
                )
            )

            # 2. Create workspace memberships
            for ws_entry in self.workspace_access:
                ws_id = ws_entry.get("workspace_id")
                ws_level = ws_entry.get("level", Level.WORKSPACE_VIEWER)
                try:
                    workspace = Workspace._base_manager.get(
                        id=ws_id, organization=self.organization
                    )
                except Workspace.DoesNotExist:
                    continue  # workspace deleted between invite and accept

                # _base_manager skips the request-workspace filter. all_objects
                # still hides a row in another workspace, then insert hits the
                # unique constraint and the accept 500s.
                WorkspaceMembership._base_manager.update_or_create(
                    workspace=workspace,
                    user=user,
                    defaults={
                        "level": ws_level,
                        "role": Level.to_ws_role(ws_level),
                        "organization_membership": org_membership,
                        "invited_by": self.invited_by,
                        "is_active": True,
                        "deleted": False,
                        "deleted_at": None,
                    },
                )

            # 3. Add to user's invited_organizations M2M
            user.invited_organizations.add(self.organization)

            # 4. Mark invite as accepted, by this account
            self.status = InviteStatus.ACCEPTED
            self.accepted_by = user
            self.save(update_fields=["status", "accepted_by"])

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def refresh_expiration(self):
        """Reset expiration by updating created_at to now."""
        self.created_at = timezone.now()
        self.save(update_fields=["created_at"])
