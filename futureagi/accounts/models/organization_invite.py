import uuid
from datetime import timedelta
from typing import Any

from django.db import IntegrityError, models, transaction
from django.db.models import F
from django.db.models.functions import Collate, Lower
from django.utils import timezone

from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.utils.base_model import BaseModel

# Inviting an existing account writes its waiting OrganizationMembership just
# after the invite, in the same request, so that row's ``updated_at`` can be a
# moment past the invite's ``created_at``. Invites sent before the refresh that
# follows that write (and invites to an account that was inactive then) keep
# that ordering. A membership change this close to the invite is the invite's
# own write, not a removal.
INVITE_OWN_WRITE_GRACE = timedelta(minutes=1)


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

    @classmethod
    def cancel_pending_for(cls, user, organization) -> int:
        """Cancel every pending invite for ``user`` in ``organization``."""
        if user is None or organization is None:
            return 0
        return (
            cls.objects.using("default")
            .filter(
                pk__in=cls.pending_for(user)
                .filter(organization=organization)
                .values("pk")
            )
            .update(status=InviteStatus.CANCELLED)
        )

    def is_for_removed_membership(self, user, org_membership) -> bool:
        """Whether ``org_membership`` was removed or deactivated rather than waiting on this invite."""
        if user is None:
            return False
        if user.is_deactivated:
            return True
        if org_membership is None:
            return False
        if not org_membership.deleted and org_membership.is_active:
            return False
        if org_membership.deleted:
            deleted_at = org_membership.deleted_at or org_membership.updated_at
            return deleted_at is None or deleted_at >= self.created_at
        if not user.is_active and not user.ever_activated:
            return False
        written_with_invite = (
            org_membership.updated_at is not None
            and org_membership.updated_at <= self.created_at + INVITE_OWN_WRITE_GRACE
        )
        if org_membership.updated_at and not written_with_invite:
            return True
        if (
            self.accepted_by_id == user.pk
            and org_membership.invited_by_id == self.invited_by_id
            and written_with_invite
        ):
            return False
        if user.organization_id == self.organization_id:
            # The account's own organization: its membership there was turned off.
            return True
        return (
            type(self)
            .objects.using("default")
            .filter(
                organization_id=self.organization_id,
                accepted_by=user,
                status=InviteStatus.ACCEPTED,
            )
            .exists()
        )

    def accept(self, user, *, restore_removed=False):
        """
        Atomically:
        1. Create OrganizationMembership (with integer level).
        2. Create WorkspaceMembership for each entry in workspace_access.
        3. Mark this invite as accepted.

        Raises ValueError if the invite is expired or not pending, or when it
        would restore a removed or deactivated membership. ``restore_removed``
        is for an organization Admin's explicit, permission-checked invite of
        that member; sign-in and the accept links never pass it.
        """
        if self.status != InviteStatus.PENDING:
            raise ValueError("This invite is no longer pending.")

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import Workspace, WorkspaceMembership

        with transaction.atomic():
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
            # A tombstone and a live row can coexist (the unique constraint
            # covers live rows only), so pick the row explicitly: the live
            # one, else the newest tombstone, else a new row. A tombstone is
            # never revived while a live row exists. Two first accepts for the
            # same person cannot both create a row: the account lock above
            # makes the second wait, and its read then finds the first's row.
            org_membership = (
                OrganizationMembership.all_objects.select_for_update()
                .filter(user=user, organization=self.organization)
                .order_by(
                    "deleted", F("deleted_at").desc(nulls_last=True), "-updated_at"
                )
                .first()
            )
            if not restore_removed and self.is_for_removed_membership(
                user, org_membership
            ):
                raise ValueError(
                    "This invite cannot restore a removed or deactivated membership."
                )

            from accounts.services.builder_plan_limit import (
                active_builder_user_ids,
                enforce_builders_plan_limit,
                invite_grants_builder,
            )

            if invite_grants_builder(self.level, self.workspace_access) and (
                user.pk not in active_builder_user_ids(self.organization, [user.pk])
            ):
                enforce_builders_plan_limit(self.organization, increment=1)
            if org_membership is None:
                try:
                    with transaction.atomic():
                        org_membership = OrganizationMembership.objects.create(
                            user=user,
                            organization=self.organization,
                            level=self.level,
                            role=Level.to_org_string(self.level),
                            invited_by=self.invited_by,
                            is_active=True,
                            deleted=False,
                            deleted_at=None,
                        )
                except IntegrityError:
                    org_membership = (
                        OrganizationMembership.all_objects.select_for_update()
                        .filter(user=user, organization=self.organization)
                        .order_by(
                            "deleted",
                            F("deleted_at").desc(nulls_last=True),
                            "-updated_at",
                        )
                        .first()
                    )
                    if org_membership is None:
                        raise
                    org_membership.level = self.level
                    org_membership.role = Level.to_org_string(self.level)
                    org_membership.invited_by = self.invited_by
                    org_membership.is_active = True
                    org_membership.deleted = False
                    org_membership.deleted_at = None
                    org_membership.removed_at = None
                    org_membership.save()
            else:
                org_membership.level = self.level
                org_membership.role = Level.to_org_string(self.level)
                org_membership.invited_by = self.invited_by
                org_membership.is_active = True
                org_membership.deleted = False
                org_membership.deleted_at = None
                org_membership.removed_at = None
                org_membership.save()

            # 2. Create workspace memberships
            granted_workspaces = []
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
                if workspace.is_active and not workspace.deleted:
                    granted_workspaces.append(workspace)

            # 3. Add to user's invited_organizations M2M
            user.invited_organizations.add(self.organization)

            # 4. Persist the invited workspace preference when no valid
            # preference already exists for this organization.
            self._persist_invited_workspace_preference(user, granted_workspaces)

            # 5. Mark invite as accepted, by this account
            self.status = InviteStatus.ACCEPTED
            self.accepted_by = user
            self.save(update_fields=["status", "accepted_by"])

            # 5b. Cancel any duplicate pending invite for the same address in
            # another letter case, clean up ungranted waiting workspace rows,
            # and record an audit entry for each superseded twin.
            from accounts.models.audit_log import AuditAction, AuditScope
            from tfc.utils.audit import log_audit

            pending_twins = list(
                type(self)
                .objects.select_for_update()
                .filter(
                    organization=self.organization,
                    target_email__iexact=self.target_email,
                    status=InviteStatus.PENDING,
                )
                .exclude(pk=self.pk)
                .order_by("pk")
            )
            # A twin addressed to another account's exact email belongs to
            # that account, not to this acceptance.
            other_account_emails = (
                set(
                    User.objects.filter(email__iexact=self.target_email)
                    .exclude(pk=user.pk)
                    .values_list("email", flat=True)
                )
                if pending_twins
                else set()
            )
            case_twins = [
                twin
                for twin in pending_twins
                if twin.target_email not in other_account_emails
                and twin.accepted_by_id in (None, user.pk)
            ]
            if case_twins:
                granted_ws_ids = {ws.id for ws in granted_workspaces}
                now = timezone.now()
                WorkspaceMembership._base_manager.filter(
                    user=user,
                    workspace__organization=self.organization,
                    is_active=False,
                    deleted=False,
                ).exclude(workspace_id__in=granted_ws_ids).update(
                    deleted=True,
                    deleted_at=now,
                )
                for twin in case_twins:
                    twin.status = InviteStatus.CANCELLED
                    twin.save(update_fields=["status"])
                    log_audit(
                        organization=self.organization,
                        action="invite.cancelled",
                        scope=AuditScope.ORGANIZATION,
                        target_id=twin.id,
                        changes={
                            "email": twin.target_email,
                            "superseded_by": str(self.id),
                        },
                        actor=user,
                    )

            # 6. Record audit entry for invite acceptance with the accepting user as actor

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

    def _persist_invited_workspace_preference(self, user, granted_workspaces):
        """Initialize the user's preferred workspace for this organization from
        the workspaces granted by this invitation, preserving unrelated org
        mappings and avoiding overwriting an already-valid preference."""
        if not granted_workspaces:
            return

        from accounts.models.workspace import Workspace

        def _is_valid_workspace(ws_id, organization=None):
            if not ws_id:
                return False
            try:
                qs = Workspace._base_manager.filter(
                    id=ws_id, is_active=True, deleted=False
                )
                if organization is not None:
                    qs = qs.filter(organization=organization)
                candidate = qs.first()
            except (ValueError, TypeError):
                return False
            if candidate is None:
                return False
            return user.can_access_workspace(candidate)

        config = dict(user.config or {})
        raw_map = config.get("orgWorkspaceMap")
        org_ws_map = dict(raw_map) if isinstance(raw_map, dict) else {}
        org_key = str(self.organization_id)

        # Deterministic selection across multi-workspace invites: prefer an
        # invited default workspace, else earliest created then lowest id.
        chosen = sorted(
            granted_workspaces,
            key=lambda ws: (not ws.is_default, ws.created_at, str(ws.id)),
        )[0]
        chosen_id = str(chosen.id)

        changes: dict[str, Any] = {}
        existing_org_ws_id = org_ws_map.get(org_key)
        if not _is_valid_workspace(existing_org_ws_id, organization=self.organization):
            legacy_id = config.get("currentWorkspaceId") or config.get(
                "defaultWorkspaceId"
            )
            if _is_valid_workspace(legacy_id, organization=self.organization):
                org_ws_map[org_key] = str(legacy_id)
                changes["orgWorkspaceMap"] = org_ws_map
            else:
                org_ws_map[org_key] = chosen_id
                changes["orgWorkspaceMap"] = org_ws_map
                for legacy_key in ("currentWorkspaceId", "defaultWorkspaceId"):
                    existing_legacy = config.get(legacy_key)
                    if user.organization_id == self.organization_id:
                        legacy_valid = _is_valid_workspace(
                            existing_legacy, organization=self.organization
                        )
                    else:
                        legacy_valid = _is_valid_workspace(existing_legacy)
                    if not legacy_valid:
                        changes[legacy_key] = chosen_id

        if changes:
            user.update_config(**changes)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def refresh_expiration(self):
        """Reset expiration by updating created_at to now."""
        self.created_at = timezone.now()
        self.save(update_fields=["created_at"])
