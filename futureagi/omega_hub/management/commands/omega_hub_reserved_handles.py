"""List the publishers whose handle or display name would be refused today (SPEC §2.3). It only
reads: a name that was accepted before stays until its owner or a maintainer changes it.

    python manage.py omega_hub_reserved_handles
"""

from django.core.management.base import BaseCommand
from django.db.models import Count

from omega_hub import reserved
from omega_hub.models import Publisher


class Command(BaseCommand):
    help = (
        "List the publishers with a handle or a display name that is reserved today. "
        "Changes nothing."
    )

    def handle(self, *args, **options):
        rows = Publisher.objects.exclude(handle=reserved.OFFICIAL_HANDLE)
        handles = names = 0
        for row in rows.annotate(size=Count("entries")).order_by("handle"):
            why = []
            if reserved.is_reserved_handle(row.handle):
                handles += 1
                why.append("handle")
            word = reserved.reserved_word_in(row.display_name)
            if word is not None:
                names += 1
                why.append(f"display name {row.display_name!r} ({word})")
            if why:
                self.stdout.write(
                    f"{row.handle}  {row.kind}  {row.tier}  entries={row.size}  "
                    f"since={row.created_at.date().isoformat()}  reserved: {', '.join(why)}"
                )
        self.stdout.write(
            f"{handles} publisher(s) with a reserved handle, "
            f"{names} with a reserved display name"
        )
