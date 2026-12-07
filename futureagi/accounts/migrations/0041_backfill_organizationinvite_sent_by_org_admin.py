from datetime import timedelta
from typing import Any

from django.db import migrations, transaction
from django.db.models import QuerySet
from django.utils import timezone

from accounts.services.invite_sender_rank import PENDING, sent_by_org_admin_ids

# large_volume_rehearsal is True: the gate takes no other value. The
# rehearsal records the backfill's run time and each batch's transaction time
# on a large invite table.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_organization_invite",
        "postgres:accounts_organization_membership",
    ],
    "mitigation": (
        "Sets sent_by_org_admin True on Pending invites that have not expired "
        "(created in the last 7 days), have a sender and no stored value, and "
        "whose sender has an active, not deleted membership row in the invite's "
        "organization at Admin or Owner now: the row's level, except the stored "
        "pair (level 8, role workspace_admin), which reads as Member, or for a "
        "row with no level its role string (Owner or Admin; a workspace role "
        "string such as workspace_admin or Workspace Admin, and any other "
        "string, is below Admin), as OrganizationMembership.level_or_legacy "
        "reads the row. Every other invite keeps the value it has: one with no "
        "stored value stays NULL; a stored True or False is not read or "
        "changed. The migration is not atomic (atomic = False). Invites are "
        "read in primary-key order, 500 at a time, and each batch runs in its "
        "own short transaction: plain SELECTs of the invite rows and of those "
        "senders' membership rows (ACCESS SHARE), then at most one UPDATE by "
        "primary key (ROW EXCLUSIVE on accounts_organization_invite, and row "
        "locks on the rows it updates until the batch commits). No ACCESS "
        "EXCLUSIVE or other table lock that blocks reads or writes is taken, and "
        "nothing is held between batches, so sign-ins and invite writes proceed "
        "during the backfill; only a write or a locking read (SELECT FOR UPDATE, "
        "as the invite accept endpoint, and an accept deciding an invite with "
        "no stored value, take) of an invite row the running batch "
        "updates waits for that batch to commit. An invite created meanwhile by "
        "code of this release has its value stored when it is created and is "
        "skipped; one created by an older process still serving during the "
        "rollout stores none, and is marked only if its primary key is past the "
        "batches already read, else it keeps NULL. The rule is the shared "
        "function sent_by_org_admin_ids (accounts/services/invite_sender_rank.py). "
        "An accept applies it to an invite still NULL, decided once, then "
        "stamped, only when the accepting account has an inactive, not deleted "
        "membership row in the invite's organization and the invite is Pending "
        "and not expired: sign-in (accept_pending_invites) and the token accept "
        "endpoint (InviteAcceptWithTokenAPIView), each through "
        "OrganizationInvite.readmit_refused. That accept takes the account row "
        "lock, then the invite row lock, decides by the sender's rank at that "
        "time, and stores True or False only while the value is still NULL; "
        "every later accept reads the stored value. The 7-day window is "
        "this migration's selection only. A "
        "failure leaves the earlier batches committed; this migration never "
        "changes a stored value, so a rerun skips the invites already marked, "
        "reads the rest "
        "again and finishes. Reverse: noop (0040's reverse drops the column)."
    ),
    "large_volume_rehearsal": True,
}

# How long an invite stays live (tfc.constants.levels.INVITE_VALIDITY_DAYS).
INVITE_VALIDITY_DAYS = 7
BATCH_SIZE = 500
# Each invite as the shared rule reads it: (id, status, sender_id,
# organization_id).
BATCH_COLUMNS = ("id", "status", "invited_by_id", "organization_id")


def _marked(apps, alias, batch) -> set[Any]:
    """The ids of the invites in ``batch``, ``(id, status, sender_id,
    organization_id)`` rows, to mark True: the shared rule
    (``invite_sender_rank.sent_by_org_admin_ids``) over the historical
    membership model, on this migration's database."""
    membership_model = apps.get_model("accounts", "OrganizationMembership")
    memberships: QuerySet = membership_model._base_manager.using(alias)
    return sent_by_org_admin_ids(memberships, batch)


def mark_pending_invites_sent_by_org_admin(apps, schema_editor):
    """Set ``sent_by_org_admin`` on live invites whose sender is an org Admin
    or Owner now.

    Only pending invites that have not expired, with no stored value and a
    sender, are read. One is marked True when its sender has an active, not
    deleted membership row in the invite's organization at Admin or higher
    now, as ``OrganizationMembership.level_or_legacy`` reads the row
    (``_marked``). Every other invite keeps the value it has: one with no
    stored value stays NULL; a stored True or False is not read or changed.
    The rule is the one the
    invite accept applies to an invite still NULL when it first reads it
    (``accounts.services.invite_sender_rank.sent_by_org_admin_ids``), with
    the sender's rank at that time: an invite this leaves NULL, or one an
    older process writes after its batch was read, is decided there once by
    the same rule, and the answer is stored. The 7-day window is this
    selection's only.

    The migration is not atomic: each batch of ``BATCH_SIZE`` invites, in
    primary-key order, is read and updated in its own transaction, which
    commits before the next batch is read. No lock that blocks reads or
    writes of the table is taken, only row locks on the rows updated, so
    sign-ins and invite writes proceed between and during batches. This
    never changes a stored value, so after a failure the earlier batches stay
    committed and a rerun skips the invites already marked, reads the rest
    again and finishes; running it again after it finished changes nothing.
    An invite created while this runs by code of this release has its value
    stored by the code that creates it, and is skipped; an org Admin's resend
    stores True on it (``OrganizationInvite.stamp_resent_by``).
    The batches commit one by one only because the migration sets
    ``atomic = False``: in an atomic migration they would all commit at the
    end.
    """
    alias = schema_editor.connection.alias
    OrganizationInvite = apps.get_model("accounts", "OrganizationInvite")
    live_since = timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS)
    unmarked = (
        OrganizationInvite._base_manager.using(alias)
        .filter(
            status=PENDING,
            created_at__gte=live_since,
            sent_by_org_admin__isnull=True,
            invited_by_id__isnull=False,
        )
        .order_by("id")
    )
    after = None
    while True:
        with transaction.atomic(using=alias):
            page = unmarked if after is None else unmarked.filter(id__gt=after)
            batch: list[tuple[Any, Any, Any, Any]] = list(
                page.values_list(*BATCH_COLUMNS)[:BATCH_SIZE]
            )
            if not batch:
                return
            marked: set[Any] = _marked(apps, alias, batch)
            if marked:
                OrganizationInvite._base_manager.using(alias).filter(
                    id__in=marked, sent_by_org_admin__isnull=True
                ).update(sent_by_org_admin=True)
        after = batch[-1][0]


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("accounts", "0040_organizationinvite_sent_by_org_admin"),
    ]

    operations = [
        migrations.RunPython(
            mark_pending_invites_sent_by_org_admin, migrations.RunPython.noop
        ),
    ]
