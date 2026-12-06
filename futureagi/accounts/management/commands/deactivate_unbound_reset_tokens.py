import uuid
from datetime import datetime, timedelta

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.db.models import DateTimeField, Exists, ExpressionWrapper, OuterRef
from django.db.models.query import QuerySet
from django.utils import timezone

from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    AuthToken,
    AuthTokenType,
)

# Every issuer of a sign-in pair creates its refresh row first and its access
# row straight after, in the same request, with one encryption and one cache
# write between them. The window stays short: a reset link issued within it
# after a sign-in by the same account is taken for that sign-in's pair.
PAIR_WINDOW: timedelta = timedelta(seconds=15)
BATCH_SIZE: int = 1000


def unbound_access_tokens(created_before: datetime, now: datetime) -> QuerySet:
    """Live access rows with no origin and no refresh row created with them.

    A reset link issued before reset rows carried an origin is such a row.
    So is an access row from a refresh exchange, and one from a Google,
    GitHub or Microsoft sign-in, which have no refresh row of their own."""
    window_start: ExpressionWrapper = ExpressionWrapper(
        OuterRef("created_at") - PAIR_WINDOW, output_field=DateTimeField()
    )
    paired_refresh: QuerySet = AuthToken._base_manager.filter(
        user_id=OuterRef("user_id"),
        auth_type=AuthTokenType.REFRESH.value,
        created_at__lte=OuterRef("created_at"),
        created_at__gte=window_start,
    )
    idle_limit: timedelta = timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES)
    live_since: datetime = now - idle_limit
    return AuthToken.no_workspace_objects.filter(
        auth_origin__isnull=True,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        created_at__lt=created_before,
        last_used_at__gte=live_since,
    ).exclude(Exists(paired_refresh))


class Command(BaseCommand):
    help = (
        "Deactivate live access rows created before a timestamp that have no "
        "origin and no refresh row created with them, as password reset links "
        "were issued before they carried an origin. A dry run, which only "
        "counts, is the default; --apply deactivates."
    )

    def add_arguments(self, parser):
        parser.add_argument("--created-before", required=True)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        if options["dry_run"] and options["apply"]:
            raise CommandError("--dry-run and --apply cannot be combined")
        try:
            created_before: datetime = datetime.fromisoformat(options["created_before"])
        except ValueError as exc:
            raise CommandError("--created-before must be ISO-8601") from exc
        if timezone.is_naive(created_before):
            created_before = timezone.make_aware(created_before)
        rows: QuerySet = unbound_access_tokens(created_before, timezone.now())
        if not options["apply"]:
            matching: int = rows.count()
            self.stdout.write(f"Would deactivate {matching} access row(s).")
            return

        token_ids: list[uuid.UUID] = list(rows.values_list("id", flat=True))
        deactivated: int = 0
        for start in range(0, len(token_ids), BATCH_SIZE):
            batch: list[uuid.UUID] = token_ids[start : start + BATCH_SIZE]
            # Deactivated, never deleted; a row turned off meanwhile is not
            # counted twice.
            deactivated += AuthToken.no_workspace_objects.filter(
                id__in=batch, is_active=True
            ).update(is_active=False)
            # The cached-session path re-checks the row, but drop the entry so
            # nothing is served from it.
            cache.delete_many([f"access_token_{token_id}" for token_id in batch])
        self.stdout.write(f"Deactivated {deactivated} access row(s).")
