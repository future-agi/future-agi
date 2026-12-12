import getpass

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Create a new user account"

    def add_arguments(self, parser):
        parser.add_argument("--email", help="User email address")
        parser.add_argument("--name", help="Full name")
        parser.add_argument("--password", help="Password (omit to be prompted)")
        parser.add_argument(
            "--staff",
            action="store_true",
            default=False,
            help="Grant Django staff status (is_staff=True)",
        )
        parser.add_argument(
            "--superuser",
            action="store_true",
            default=False,
            help="Grant Django superuser status (is_superuser=True; implies --staff)",
        )

    def handle(self, *args, **options):
        email = options["email"] or input("Email: ").strip()
        name = options["name"] or input("Full name: ").strip()
        password = options["password"] or getpass.getpass("Password: ")

        from accounts.utils import create_owner_account

        try:
            user = create_owner_account(email, name, password, telemetry_source="cli")
        except ValidationError as exc:
            raise CommandError("\n".join(exc.messages)) from None

        is_superuser = bool(options.get("superuser"))
        is_staff = bool(options.get("staff")) or is_superuser
        update_fields = []
        if is_staff and not user.is_staff:
            user.is_staff = True
            update_fields.append("is_staff")
        if is_superuser and not user.is_superuser:
            user.is_superuser = True
            update_fields.append("is_superuser")
        if update_fields:
            user.save(update_fields=update_fields)

        self.stdout.write(
            self.style.SUCCESS(f"User '{user.email}' created successfully.")
        )
        self.stdout.write("You can now log in at your instance URL.")
