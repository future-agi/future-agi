import uuid
from datetime import timedelta
from typing import Any

from django.db import models, transaction
from django.utils import timezone

from accounts.services.invite_sender_rank import sent_by_org_admin_ids
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.utils.base_model import BaseModel


class InviteStatus:
    PENDING = "Pending"
    ACCEPTED = "Accepted"
    CANCELLED = "Cancelled"
    EXPIRED = "Expired"


READMIT_REFUSED_MESSAGE = (
    "This invitation is no longer valid. Ask an admin to send a new one."
)

# The answer to a resend below organization Admin of an invite not stored as
# sent by an organization Admin or Owner (``resend_refused``).
RESEND_REFUSED_MESSAGE = "only an organization admin can resend this invitation"


class InviteReadmitRefused(ValueError):
    """Accepting would bring back a member removed from the organization, and
    the invite does not count as sent by an organization Admin or Owner
    (``readmit_refused``). For an invite that had none stored, that answer is
    stored, and when a row waiting on it is one nothing shows was ever a
    member's, the invite is cancelled with the stamp and the row kept
    (``counts_as_sent_by_org_admin``). The membership stays off. Any other
    such invite stays pending, and a later accept reads the same answer."""

    def __init__(self):
        super().__init__(READMIT_REFUSED_MESSAGE)


class OrganizationInvite(BaseModel):
    """
    Invite to an organization.

    Status field tracks the invite lifecycle:
    - Pending: invite is active and awaiting acceptance
    - Accepted: user accepted the invite
    - Cancelled: admin cancelled the invite, or an accept refused it with a
      row waiting on it, which stays (``counts_as_sent_by_org_admin``)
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

    # Whether the sender was an organization Admin or Owner here when they
    # sent this invite, written with ``invited_by``. Only such an invite
    # writes memberships before it is accepted (the legacy dual write, always
    # inactive), so the accept reads this, never the sender's level now. Null
    # for an invite sent before this field existed and not marked by
    # migration 0041 or by an org Admin's resend (``stamp_resent_by``), and
    # for one written by an older process during the rollout. A null one is
    # decided once, then stamped: the first accept that asks reads the
    # sender's rank then by 0041's rule and stores the answer
    # (``counts_as_sent_by_org_admin``).
    sent_by_org_admin = models.BooleanField(null=True, default=None)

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

    def readmit_refused(self, user):
        """Whether accepting would turn back on a membership here that was
        turned off, a removed member's, on an invite that does not count as
        sent by an organization Admin or Owner.

        Only an organization Admin or Owner brings a removed member back. An
        invite sent below org Admin writes no membership before it is
        accepted, so an inactive one here is read as the removal, not as one
        waiting on this invite. Every exit from Pending keeps such a row of
        an account that has been active (``leave_pending``). The sender's
        rank is the one stored when the invite was sent
        (``sent_by_org_admin``): a sender demoted, removed or promoted since
        does not change the answer. An invite with no stored rank is decided
        once, then stamped (``counts_as_sent_by_org_admin``), and cancelled
        when a row waits on it, which stays: the only writes here, and only
        for such an invite.
        """
        from accounts.models.organization_membership import OrganizationMembership

        removed = OrganizationMembership._base_manager.filter(
            user=user,
            organization=self.organization,
            is_active=False,
            deleted=False,
        ).exists()
        if not removed:
            return False
        return not self.counts_as_sent_by_org_admin(user)

    def counts_as_sent_by_org_admin(self, user=None) -> bool:
        """Whether this invite counts as sent by an organization Admin or
        Owner, for an accept by ``user`` that would bring back a removed
        member (``readmit_refused``).

        The stored ``sent_by_org_admin`` when there is one; a stored True or
        False is never changed here. An invite with none (sent before it was
        recorded and not marked by migration 0041, or written by an older
        process still serving during the rollout) is decided once, then
        stamped:

        - In its own transaction, under ``user``'s account row lock when
          there is one and then the invite row lock, the stored value and
          status are read again. One still with none, and still pending,
          gets the value 0041's rule gives it now
          (``invite_sender_rank.sent_by_org_admin_ids``, the function 0041
          calls): True when its sender has an active, not deleted membership
          row here at Admin or higher now, as ``level_or_legacy`` reads it.
        - When that answer is False and ``user`` has a row here read as
          waiting on the invite, read while the invite still has no stored
          rank (``waiting_rows``): one an older Admin invite wrote before the
          account was ever a member here, not one ``_was_member_here``
          supports. The invite is then cancelled in the same statement that
          stores False, and the row stays as it is, inactive
          (``leave_pending``): a later invite sent below org Admin still
          reads it as a removal and is refused. It comes back on only by the
          accept of a new org Admin's or Owner's invite, or by Reactivate. A
          False with no such row leaves the invite pending.
        - The answer, True or False, is stored only while none is
          (``sent_by_org_admin__isnull=True``), and the transaction ends
          before the caller acts on it, so a refusal keeps it. Every later
          read returns it: a sender promoted or demoted since does not change
          it. Of two first reads at once, the second waits for the lock and
          reads the first one's answer.
        - An invite no longer pending stores nothing and counts as not sent
          by an org Admin (the accept refuses it before it asks).

        0041's 7-day window is not read: the accept refuses an expired
        invite before it asks. Nothing else on the invite or its rows is
        written.
        """
        if self.sent_by_org_admin is not None:
            return self.sent_by_org_admin
        from accounts.models.organization_membership import OrganizationMembership

        with transaction.atomic():
            if user is not None:
                # The account row first, then the invite row, then the
                # membership rows read below (``User.lock_row``).
                user.lock_row()
            locked: tuple[Any, Any, Any, Any] | None = (
                OrganizationInvite._base_manager.select_for_update()
                .filter(pk=self.pk)
                .values_list(
                    "status", "invited_by_id", "organization_id", "sent_by_org_admin"
                )
                .first()
            )
            if locked is None:
                return False
            status, sender_id, organization_id, stored = locked
            if stored is None:
                if status != InviteStatus.PENDING:
                    return False
                invite: tuple[Any, Any, Any, Any] = (
                    self.pk,
                    status,
                    sender_id,
                    organization_id,
                )
                rows: models.QuerySet = OrganizationMembership._base_manager.all()
                stored = self.pk in sent_by_org_admin_ids(rows, [invite])
                cancelled = False
                if not stored and user is not None:
                    # Read as an invite with no stored rank. A row read as
                    # waiting on it stays; the invite is cancelled with the
                    # stamp, in one statement.
                    self.sent_by_org_admin = None
                    waiting = self.waiting_rows(user)
                    cancelled = waiting is not None and waiting.exists()
                written: dict[str, Any] = {"sent_by_org_admin": stored}
                if cancelled:
                    written["status"] = InviteStatus.CANCELLED
                OrganizationInvite._base_manager.filter(
                    pk=self.pk, sent_by_org_admin__isnull=True
                ).update(**written)
                if cancelled:
                    self.status = InviteStatus.CANCELLED
        self.sent_by_org_admin = stored
        return bool(stored)

    def waiting_rows(self, user) -> models.QuerySet | None:
        """``user``'s inactive, not deleted organization row here read as
        waiting on this invite, or None when no row is. Reads only: an
        accept that first decides an invite False cancels the invite when a
        row is and keeps the row (``counts_as_sent_by_org_admin``). No path
        drops such a row of an account that has been active.

        No membership row records whether it was ever active, so a row
        counts as waiting on this invite only when nothing shows the account
        was ever a member here (``_was_member_here``), no other live invite
        here names the address, and the invite:

        - was sent by an org Admin or Owner (``sent_by_org_admin`` True):
          only such an invite writes memberships before accept; or
        - has no stored rank (sent before it was recorded).

        A row ``_was_member_here`` supports is a removed member's, kept for
        Reactivate and read by a later invite as a removal; an org Admin's
        resend that stores True writes no membership, so it never makes
        such a row one waiting on the invite. An invite sent below org Admin
        (False) wrote no membership, so no row waits on it.

        An invite with no stored rank is read by the rule above, not by the
        sender's rank now: a cancelled invite is no longer pending, so
        Reactivate's pending invite check no longer guards its row, and a
        sender demoted since sending would leave a row that never was
        accepted for Reactivate.
        """
        from accounts.models.organization_membership import OrganizationMembership

        if self.sent_by_org_admin is False:
            return None
        if self._was_member_here(user):
            return None
        others = OrganizationInvite.objects.filter(
            organization=self.organization,
            target_email__iexact=user.email,
            status=InviteStatus.PENDING,
        ).exclude(pk=self.pk)
        if any(not other.is_expired for other in others):
            return None
        # The organization row only: a later invite reads it to decide
        # whether the membership comes back at once.
        return OrganizationMembership._base_manager.filter(
            user=user,
            organization=self.organization,
            is_active=False,
            deleted=False,
        )

    def leave_pending(self, status: str) -> None:
        """Take this pending invite out of Pending, to ``status``: an expired
        one an attach replaces, or one whose link is opened after it
        expired.

        No membership row is dropped or soft-deleted here, as on every
        other exit from Pending: a cancel by anyone (``InviteCancelAPIView``),
        removing a person who has not joined (``MemberRemoveAPIView``) and an
        accept that cancels it (``counts_as_sent_by_org_admin``). Only the
        rows of an account never active go, with a cancel or a removal: it
        holds no removal to keep. Nothing on an inactive organization row
        tells one waiting on this invite from a removed member's, so the row
        stays: a later invite sent below org Admin still reads it as a
        removal and is refused (``readmit_refused``). No invite turns it on
        before its accept: an org Admin's or Owner's invite waits for the
        accept like any other, and Reactivate by an org Admin or Owner is the
        one way to turn it on without one.
        """
        self.status = status
        self.save(update_fields=["status"])

    def _was_member_here(self, user):
        """Whether anything shows ``user`` was an active member here once:
        this is its legacy organization, or it accepted an invite here (an
        invite accepted before ``accepted_by`` existed counts by address).
        A member added here with no invite leaves no such trace."""
        if user.organization_id == self.organization_id:
            return True
        accepted = OrganizationInvite._base_manager.filter(
            organization_id=self.organization_id, status=InviteStatus.ACCEPTED
        )
        if accepted.filter(accepted_by=user).exists():
            return True
        return accepted.filter(
            accepted_by__isnull=True, target_email__iexact=user.email
        ).exists()

    def accept(self, user, *, first_activation=False):
        """
        Atomically:
        1. Create OrganizationMembership (with integer level).
        2. Create WorkspaceMembership for each entry in workspace_access.
        3. Mark this invite as accepted.

        Raises ValueError if the invite is expired or not pending.

        An account that has been active before is checked first
        (``readmit_refused``): when this accept would bring back a removed
        member on an invite that does not count as sent by an org Admin or
        Owner, ``InviteReadmitRefused`` (a ValueError) is raised. For an
        invite that had none stored, that answer is stored (decided once,
        then stamped: ``counts_as_sent_by_org_admin``); when a row waiting
        on it is one nothing shows was ever a member's, the invite is
        cancelled with the stamp and the row kept, inactive. Otherwise the
        invite stays pending, and a later accept reads the same answer.
        ``first_activation`` is for the invite link, whose account this
        accept turns on for the first time: it was never a member, so it was
        never removed.
        """
        if self.status != InviteStatus.PENDING:
            raise ValueError("This invite is no longer pending.")
        # The status and age as stored, not as this object was loaded: a
        # cancel since then refuses, and a resend restarts the age. An
        # expired invite is refused before ``readmit_refused`` asks, so no
        # answer is stored for it. Both are read again under the locks below.
        self.refresh_from_db(fields=["status", "created_at"])
        if self.status != InviteStatus.PENDING:
            raise ValueError("This invite is no longer pending.")
        if self.is_expired:
            raise ValueError("This invite has expired.")
        if not first_activation and self.readmit_refused(user):
            raise InviteReadmitRefused()

        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import Workspace, WorkspaceMembership

        with transaction.atomic():
            # Lock order, as on every member-changing path: the account row,
            # then this invite, then the membership rows written below. A role
            # update that rewrites this invite takes the same order, so the two
            # wait on each other instead of deadlocking. Re-read the invite
            # under its lock so a level, access or status changed since it was
            # loaded is the one applied.
            user.lock_row()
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
            if self.is_expired:
                raise ValueError("This invite has expired.")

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

    def resend_refused(self, actor) -> bool:
        """Whether ``actor`` may not resend this invite. Reads only; the
        stored value is read again, not taken from this instance.

        An org Admin or Owner here (``is_org_admin_here``) may resend any
        invite: it is a send of their own (``stamp_resent_by``). Below org
        Admin a resend is refused when the invite:

        - has no stored rank: its answer for a removed member is not yet
          decided (``counts_as_sent_by_org_admin``); or
        - is stored False and accepting it would be a readmit: the address
          has an inactive, not deleted organization row here
          (``_readmits``), so the accept refuses it.

        A resend below org Admin of an invite stored True, or stored False to
        an address with no such row, goes ahead. The caller refuses before
        any write, the expiry included, with ``RESEND_REFUSED_MESSAGE``.
        """
        if actor is not None and is_org_admin_here(actor, self.organization_id):
            return False
        stored: bool | None = (
            OrganizationInvite._base_manager.filter(pk=self.pk)
            .values_list("sent_by_org_admin", flat=True)
            .first()
        )
        if stored is None:
            return True
        return stored is False and self._readmits()

    def _readmits(self) -> bool:
        """Whether the account at this invite's address has an inactive, not
        deleted organization row here: accepting would turn back on a
        membership that was turned off (``readmit_refused``)."""
        from accounts.models.organization_membership import OrganizationMembership

        return OrganizationMembership._base_manager.filter(
            user__email__iexact=self.target_email,
            organization_id=self.organization_id,
            is_active=False,
            deleted=False,
        ).exists()

    def stamp_resent_by(self, actor):
        """Store that an org Admin or Owner sent this invite when ``actor``,
        who resends it now, is one here (``is_org_admin_here``). Call after
        ``resend_refused`` and before the resend brings it back.

        A resend is a send: an invite an org Admin brings back is theirs,
        whatever was stored before (False, or none: sent before it was
        recorded and not marked by migration 0041, e.g. one already expired
        when it ran), so accepting it may bring back a removed member, as
        their own new invite would. It writes no membership and turns
        nothing on: the person's accept still does. An actor below org Admin
        stores nothing (``resend_refused`` decides whether they may resend at
        all).

        The write is taken under the locks the other invite writes take, in
        the same order: ``actor``'s account row, then the invite row. The
        status and stored value are read again under them, and the actor's
        rank too, so an invite a first decision has just stamped and
        cancelled (``counts_as_sent_by_org_admin``), or a demotion committed
        meanwhile, is seen. Only a pending invite is written.
        """
        if actor is None or self.sent_by_org_admin is True:
            return
        with transaction.atomic():
            actor.lock_row()
            locked: tuple[Any, Any] | None = (
                OrganizationInvite._base_manager.select_for_update()
                .filter(pk=self.pk)
                .values_list("status", "sent_by_org_admin")
                .first()
            )
            if locked is None:
                return
            status, stored = locked
            if stored is True:
                self.sent_by_org_admin = True
                return
            if status != InviteStatus.PENDING:
                return
            if not is_org_admin_here(actor, self.organization_id):
                return
            OrganizationInvite._base_manager.filter(
                pk=self.pk, status=InviteStatus.PENDING
            ).update(sent_by_org_admin=True)
        self.sent_by_org_admin = True

    def refresh_expiration(self):
        """Reset expiration by updating created_at to now."""
        self.created_at = timezone.now()
        self.save(update_fields=["created_at"])


def is_org_admin_here(user, organization_id):
    """Whether ``user`` has an active, not deleted membership row in the
    organization at Admin or higher now, as ``level_or_legacy`` reads the
    row (a workspace role string, and the stored pair (8,
    "workspace_admin"), read below Admin). The legacy organization fields on
    the account are not read. The same rule as
    migration 0041's (``invite_sender_rank.sent_by_org_admin_ids``), read
    here for the account resending an invite, and for the account turning a
    membership back on (``MemberReactivateAPIView``)."""
    from accounts.models.organization_membership import OrganizationMembership

    rows = OrganizationMembership._base_manager.filter(
        user=user,
        organization_id=organization_id,
        is_active=True,
        deleted=False,
    )
    return any(row.level_or_legacy >= Level.ADMIN for row in rows)
