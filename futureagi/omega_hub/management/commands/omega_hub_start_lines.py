"""Store how the downloaded files of a published version start, for the versions that have no such answer
yet. A version gets it when it is published; the ones from before that need this command once. Run it with
`--again` after `seeds/npm-packages.json` has changed.

    python manage.py omega_hub_start_lines [--again]
"""

from django.core.management.base import BaseCommand

from omega_hub.models import Version
from omega_hub.services import bundles, starting, storage


class Command(BaseCommand):
    help = "Store the start lines of published versions that have none yet."

    def add_arguments(self, parser):
        parser.add_argument(
            "--again",
            action="store_true",
            help="Make them anew for every version.",
        )

    def handle(self, *args, again, **options):
        versions = Version.objects.exclude(status=Version.Status.REMOVED)
        if not again:
            versions = versions.exclude(capabilities__has_key=starting.STORED)
        made = left = 0
        for version in versions.select_related("entry__publisher").order_by("pk"):
            name = f"{version.entry.ref}@{version.version}"
            try:
                files = bundles.read_canonical(storage.read_bytes(version.bundle_key))
            except Exception as exc:  # noqa: BLE001 - one unreadable version stops none of the others
                left += 1
                self.stdout.write(
                    f"{name}: its files cannot be read ({exc.__class__.__name__})"
                )
                continue
            answer = starting.to_store(version.manifest or {}, files)
            if not answer:
                left += 1
                self.stdout.write(f"{name}: no lines, its files are not as expected")
                continue
            version.capabilities = {**version.capabilities, **answer}
            version.save(update_fields=["capabilities", "updated_at"])
            made += 1
        self.stdout.write(f"{made} version(s) stored, {left} left")
