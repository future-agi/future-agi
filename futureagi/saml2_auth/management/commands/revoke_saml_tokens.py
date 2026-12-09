from django.core.management.base import BaseCommand

from accounts.models.auth_token import AuthToken, AuthTokenOrigin
from accounts.services.credential_generation import recheck_open_sockets

# Users whose SAML credentials one statement revokes.
USERS_PER_BATCH = 500


class Command(BaseCommand):
    help = "Deactivate all active SAML-origin access tokens."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        tokens = AuthToken.no_workspace_objects.filter(
            auth_origin=AuthTokenOrigin.SAML, is_active=True
        )
        if options["dry_run"]:
            count = tokens.count()
            self.stdout.write(f"Would revoke {count} SAML access token(s).")
            return
        # Credentials are revoked by user, so every revoked credential's user
        # is known: that user's open sockets check their sign-in at once, and
        # those opened with a revoked credential close with 4001.
        user_ids = list(tokens.order_by().values_list("user_id", flat=True).distinct())
        count = 0
        for start in range(0, len(user_ids), USERS_PER_BATCH):
            batch = user_ids[start : start + USERS_PER_BATCH]
            count += tokens.filter(user_id__in=batch).update(is_active=False)
            for user_id in batch:
                recheck_open_sockets(user_id)
        self.stdout.write(f"Revoked {count} SAML access token(s).")
