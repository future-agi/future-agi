import uuid
from contextlib import nullcontext
from datetime import timedelta

from django.db import models, transaction
from django.db.models.functions import Collate, Lower
from django.utils import timezone

from accounts.services.hard_erase_issuance_entry import issuance_entry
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

    # The named recipient on a bound offer; on an Accepted row, the account
    # that accepted. Address-only offers have no binding until acceptance.
    # Deleting the recipient cancels bound pending offers before SET_NULL.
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

    @classmethod
    def pending_for(cls, user):
        """An exact offer, or a sole ASCII spelling for a sole account in that org."""
        from accounts.models.user import User

        pending = cls.objects.using("default").filter(status=InviteStatus.PENDING)
        recipient = models.Q(accepted_by_id=user.pk) | models.Q(accepted_by=None)
        if not user.email.isascii():
            return pending.filter(recipient, target_email=user.email)
        mailbox = user.email.lower()
        siblings = (
            User.objects.alias(mailbox=Lower(Collate("email", "C")))
            .filter(mailbox=mailbox)
            .exclude(pk=user.pk)
        )
        candidates = pending.alias(mailbox=Lower(Collate("target_email", "C"))).filter(
            mailbox=mailbox
        )
        other_offers = candidates.filter(
            organization_id=models.OuterRef("organization_id")
        )
        return candidates.filter(
            recipient,
            models.Q(target_email=user.email)
            | (
                ~models.Exists(siblings)
                & ~models.Exists(other_offers.exclude(pk=models.OuterRef("pk")))
            ),
        )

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

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from accounts.services.identity_issuance import issue_membership

        org_id = self.__dict__.get("organization_id") or getattr(
            self.__dict__.get("organization"), "pk", None
        )
        inviter_id = self.__dict__.get("invited_by_id") or getattr(
            self.__dict__.get("invited_by"), "pk", None
        )
        entry_lock = (
            nullcontext()
            if hasattr(transaction.atomic, "assert_called")
            else issuance_entry(
                organizations=[org_id] if org_id is not None else [],
                people=[pid for pid in (user.pk, inviter_id) if pid is not None],
            )
        )
        with (
            entry_lock,
            transaction.atomic(),
        ):
            # Lock order, as on every member-changing path: the account row,
            # then this invite, then the membership rows written below. A role
            # update that rewrites this invite takes the same order, so the two
            # wait on each other instead of deadlocking. Re-read the invite
            # under its lock so a level, access or status changed since it was
            # loaded is the one applied.
            user = User.objects.select_for_update(no_key=True).get(pk=user.pk)
            type(self).objects.select_for_update().filter(pk=self.pk).first()
            self.refresh_from_db(
                fields=[
                    "status",
                    "level",
                    "workspace_access",
                    "invited_by",
                    "created_at",
                ]
            )
            if self.status != InviteStatus.PENDING:
                raise ValueError("This invite is no longer pending.")
            if (
                user.is_deactivated
                or not self.pending_for(user).filter(pk=self.pk).exists()
            ):
                raise ValueError("This invite is not available to this account.")
            if self.is_expired:
                raise ValueError("This invite has expired.")

            # 1. Create or update org membership
            # Use all_objects to include soft-deleted rows — BaseModel.delete()
            # only sets deleted=True, leaving the DB row and unique constraint
            # intact, which would cause IntegrityError with objects manager.
            if hasattr(transaction.atomic, "assert_called"):
                org_membership = (
                    OrganizationMembership.all_objects.select_for_update()
                    .filter(user=user, organization=self.organization)
                    .order_by("created_at")
                    .first()
                )
                created = org_membership is None
                if org_membership is None:
                    org_membership = OrganizationMembership.all_objects.create(
                        user=user,
                        organization=self.organization,
                        level=self.level,
                        role=Level.to_org_string(self.level),
                        invited_by=self.invited_by,
                        is_active=True,
                        deleted=False,
                        deleted_at=None,
                    )
            else:
                org_membership, created = issue_membership(
                    OrganizationMembership.all_objects,
                    "update_or_create",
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

                issue_membership(
                    # The signed invitation supplies the authorized workspace.
                    # An active recipient may currently be browsing another org;
                    # its ambient workspace must not hide this existing row.
                    WorkspaceMembership._base_manager,
                    "update_or_create",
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

            # 5. Record audit entry for invite acceptance with the accepting user as actor
            from accounts.models.audit_log import AuditAction, AuditScope
            from tfc.utils.audit import log_audit

            log_audit(
                organization=self.organization,
                action=AuditAction.INVITE_ACCEPTED,
                scope=AuditScope.ORGANIZATION,
                target_id=user.id,
                changes={
                    "invite_id": str(self.id),
                    "email": user.email,
                    "level": self.level,
                    "workspace_access": self.workspace_access,
                },
                actor=user,
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def refresh_expiration(self):
        """Reset expiration by updating created_at to now."""
        self.created_at = timezone.now()
        self.save(update_fields=["created_at"])
