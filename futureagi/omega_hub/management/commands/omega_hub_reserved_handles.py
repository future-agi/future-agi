"""List the publishers whose handle would be refused today (SPEC §2.3). It only reads: a handle that
was accepted before stays until a maintainer renames it.

    python manage.py omega_hub_reserved_handles
"""

from django.core.management.base import BaseCommand
from django.db.models import Count

from omega_hub import reserved
from omega_hub.models import Publisher


class Command(BaseCommand):
    help = "List the publishers with a handle that is reserved today. Changes nothing."

    def handle(self, *args, **options):
        rows = Publisher.objects.exclude(handle=reserved.OFFICIAL_HANDLE)
        found = [
            row
            for row in rows.annotate(size=Count("entries")).order_by("handle")
            if reserved.is_reserved_handle(row.handle)
        ]
        for row in found:
            self.stdout.write(
                f"{row.handle}  {row.kind}  {row.tier}  entries={row.size}  "
                f"since={row.created_at.date().isoformat()}"
            )
        self.stdout.write(f"{len(found)} publisher(s) with a reserved handle")
