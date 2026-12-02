from django.db import migrations, transaction
from django.db.models import Exists, F, OuterRef, Q

BATCH = 500
REFRESH = "refresh"
ACCEPTED = "Accepted"


def stamp_previously_active_accounts(apps, schema_editor):
    """Set ``activated_at`` on every account that has been active.

    An active account has been. An inactive one has been if it holds a refresh
    token (one is made at every sign-in and invite accept, and none is ever
    deleted), if an invite to its address was accepted, or if it has no
    inviter: every flow that creates an inactive account sets ``invited_by``.
    The rest have never signed in and stay NULL, as invitees awaiting a first
    activation. ``created_at`` stands in for the unknown activation time.

    Walks matching accounts in id order, 500 at a time, each batch committed on
    its own. A stamped row no longer matches, so a re-run is a no-op.
    """
    User = apps.get_model("accounts", "User")
    AuthToken = apps.get_model("accounts", "AuthToken")
    OrganizationInvite = apps.get_model("accounts", "OrganizationInvite")

    signed_in = AuthToken._base_manager.filter(
        user_id=OuterRef("pk"), auth_type=REFRESH
    )
    accepted = OrganizationInvite._base_manager.filter(
        target_email__iexact=OuterRef("email"), status=ACCEPTED
    )
    candidates = (
        User._base_manager.filter(activated_at__isnull=True)
        .filter(
            Q(is_active=True)
            | Q(invited_by__isnull=True)
            | Q(Exists(signed_in))
            | Q(Exists(accepted))
        )
        .order_by("pk")
    )
    after = None
    while True:
        page = candidates if after is None else candidates.filter(pk__gt=after)
        batch = list(page.values_list("pk", flat=True)[:BATCH])
        if not batch:
            return
        after = batch[-1]
        with transaction.atomic():
            User._base_manager.filter(pk__in=batch, activated_at__isnull=True).update(
                activated_at=F("created_at")
            )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("accounts", "0034_user_activated_at"),
    ]

    operations = [
        migrations.RunPython(
            stamp_previously_active_accounts, migrations.RunPython.noop
        ),
    ]
