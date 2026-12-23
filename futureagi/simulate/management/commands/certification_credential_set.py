"""
Store the credentials a production certification case launches its agent with.

Values come from files or from this process's environment, never from the
command line, and are never printed. Storing a set again replaces it.

Usage:
    python manage.py certification_credential_set \\
        --organization <organization_id> \\
        --name ride-booking-production-test \\
        --file GOOGLE_APPLICATION_CREDENTIALS_JSON=/secure/vertex.json \\
        --env GOOGLE_CLOUD_PROJECT --env LIVEKIT_API_KEY
"""

from __future__ import annotations

import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from accounts.models import Organization
from simulate.certification.manifest import CREDENTIAL_SET_RE
from simulate.services.certification_credentials import store_credential_set


class Command(BaseCommand):
    help = "Store a named certification credential set in the platform vault."

    def add_arguments(self, parser):
        parser.add_argument("--organization", required=True)
        parser.add_argument("--name", required=True)
        parser.add_argument("--file", action="append", default=[], metavar="ALIAS=PATH")
        parser.add_argument("--env", action="append", default=[], metavar="ALIAS")

    def handle(self, *args, **options):
        name = options["name"]
        if not CREDENTIAL_SET_RE.match(name):
            raise CommandError(f"{name!r} is not a credential set name")
        try:
            organization = Organization.objects.get(id=options["organization"])
        except (Organization.DoesNotExist, ValueError) as exc:
            raise CommandError("organization not found") from exc

        values: dict[str, str] = {}
        for item in options["file"]:
            alias, sep, path = item.partition("=")
            if not sep:
                raise CommandError(f"--file takes ALIAS=PATH, got {item!r}")
            try:
                values[alias] = Path(path).read_text().strip()
            except OSError as exc:
                raise CommandError(f"cannot read the file for {alias}") from exc
        for alias in options["env"]:
            if alias not in os.environ:
                raise CommandError(f"{alias} is not set in this environment")
            values[alias] = os.environ[alias]

        try:
            credential_set = store_credential_set(organization, name, values)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            f"Stored credential set {name}: {', '.join(sorted(credential_set.refs))}"
        )
