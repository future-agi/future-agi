"""List the versions on the Hub whose package.json has a script that is not on the short list of today
(`starting.SCRIPTS`). It only reads: whether such a version stays is for a maintainer to decide.

    python manage.py omega_hub_other_scripts
"""

from django.core.management.base import BaseCommand

from omega_hub.models import Version
from omega_hub.services import bundles, starting, storage


class Command(BaseCommand):
    help = (
        "List the versions whose package.json has a script that is not on the short list. "
        "Changes nothing."
    )

    def handle(self, *args, **options):
        versions = Version.objects.exclude(status=Version.Status.REMOVED)
        looked = found = 0
        for version in versions.select_related("entry__publisher").order_by("pk"):
            looked += 1
            name = f"{version.entry.ref}@{version.version}"
            try:
                files = bundles.read_canonical(storage.read_bytes(version.bundle_key))
                names = [
                    *starting.other_scripts(files["entry"]),
                    *(
                        f"source/{one}"
                        for one in starting.other_scripts(files["source"])
                    ),
                ]
            except Exception as exc:  # noqa: BLE001 - one unreadable version stops none of the others
                names = [f"its files cannot be read ({exc.__class__.__name__})"]
            if names:
                found += 1
                self.stdout.write(f"{name}  {version.entry.status}  {', '.join(names)}")
        self.stdout.write(f"{looked} version(s) looked at, {found} to look into")
