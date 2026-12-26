"""List the versions on the Hub with a script that is not on the short list of today
(`starting.SCRIPTS`), with a settings file of a package manager (`starting.SETTINGS`), or with an
Omega package that is not asked for by its published name. It only reads: whether such a version stays
is for a maintainer to decide.

    python manage.py omega_hub_other_scripts
"""

from django.core.management.base import BaseCommand

from omega_hub.models import Version
from omega_hub.services import bundles, starting, storage


class Command(BaseCommand):
    help = (
        "List the versions with a script that is not on the short list, with a settings file "
        "of a package manager, or with an Omega package that is not asked for by its published "
        "name. Changes nothing."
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
                    f"{'source/' if part == 'source' else ''}{one}"
                    for part in ("entry", "source")
                    for one in (
                        *starting.other_scripts(files[part]),
                        *starting.settings_files(files[part]),
                        *starting.other_places(files[part]),
                    )
                ]
            except Exception as exc:  # noqa: BLE001 - one unreadable version stops none of the others
                names = [f"its files cannot be read ({exc.__class__.__name__})"]
            if names:
                found += 1
                self.stdout.write(f"{name}  {version.entry.status}  {', '.join(names)}")
        self.stdout.write(f"{looked} version(s) looked at, {found} to look into")
