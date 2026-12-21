from datetime import datetime

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from accounts.models.auth_token import AuthToken, AuthTokenType
from sockets.membership import revalidate_user_sockets


class Command(BaseCommand):
    help = "Deactivate legacy unscoped access tokens created before a timestamp."

    def add_arguments(self, parser):
        parser.add_argument("--created-before", required=True)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        try:
            created_before = datetime.fromisoformat(options["created_before"])
        except ValueError as exc:
            raise CommandError("--created-before must be ISO-8601") from exc
        if timezone.is_naive(created_before):
            created_before = timezone.make_aware(created_before)
        tokens = AuthToken.no_workspace_objects.filter(
            auth_origin__isnull=True,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            created_at__lt=created_before,
        )
        count = tokens.count()
        if options["dry_run"]:
            self.stdout.write(f"Would revoke {count} unscoped access token(s).")
            return
        # Read before the update: the queryset matches active rows only.
        rows = list(tokens.values_list("id", "user_id"))
        token_ids = [token_id for token_id, _ in rows]
        user_ids = {user_id for _, user_id in rows}
        tokens.update(is_active=False)
        # The cached-session path does not re-read is_active, so a session
        # in use stays live until its cache entry goes.
        cache.delete_many([f"access_token_{token_id}" for token_id in token_ids])
        # Sockets opened with these tokens close.
        for user_id in user_ids:
            revalidate_user_sockets(user_id)
        self.stdout.write(f"Revoked {count} unscoped access token(s).")
