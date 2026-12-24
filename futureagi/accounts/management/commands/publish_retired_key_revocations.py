"""Deploy-time replay of retired-key cache invalidation (safe to repeat)."""

from django.core.management.base import BaseCommand

from accounts.api_key_constants import RETIREMENT_REASON
from accounts.api_key_revocation import publish_key_revocation
from accounts.models import OrgApiKey
from accounts.services.retirement_rows import retire_connections


class Command(BaseCommand):
    help = "Publish every retired API key's cache invalidation and flag MCP reconnects."

    def handle(self, *args, **options):
        rows = OrgApiKey._base_manager.filter(retired_reason=RETIREMENT_REASON)
        count = 0
        for key in rows.iterator(chunk_size=500):
            publish_key_revocation(key, strict=True)
            count += 1
        # Flag MCP connections through the journaling path so prior state is
        # always recorded and run_retirement is never locked out.
        retire_connections()
        self.stdout.write(
            f"Published revocation for {count} retired keys; safe to rerun."
        )
