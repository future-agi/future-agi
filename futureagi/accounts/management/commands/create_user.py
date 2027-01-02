import getpass
import os
import socket

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


def _os_invoker():
    """Who ran the command on this machine, for the privileged-grant audit row.

    ``getpass.getuser()`` raises when the uid has no passwd entry and no login
    variable is set (some container runtimes), so fall back to the uid.
    """
    try:
        os_user = getpass.getuser()
    except Exception:  # noqa: BLE001 - KeyError/OSError differ by Python version
        os_user = f"uid:{os.getuid()}" if hasattr(os, "getuid") else "unknown"
    try:
        host = socket.gethostname()
    except OSError:
        host = ""
    return {
        "os_user": os_user,
        "sudo_user": os.environ.get("SUDO_USER", ""),
        "host": host,
    }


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
            help=(
                "Grant Django staff status (is_staff=True, which enables Django admin and "
                "SOS support impersonation; NOT required for omega_rollout operators)"
            ),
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

        from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
        from accounts.utils import create_owner_account

        is_superuser = bool(options.get("superuser"))
        is_staff = bool(options.get("staff")) or is_superuser

        try:
            with transaction.atomic():
                user = create_owner_account(
                    email, name, password, telemetry_source="cli"
                )
                update_fields = []
                if is_staff and not user.is_staff:
                    user.is_staff = True
                    update_fields.append("is_staff")
                if is_superuser and not user.is_superuser:
                    user.is_superuser = True
                    update_fields.append("is_superuser")
                if update_fields:
                    user.save(update_fields=update_fields)
                    if user.organization_id is not None:
                        AuditLog.objects.create(
                            organization_id=user.organization_id,
                            actor=None,
                            action=AuditAction.USER_PRIVILEGED_CREATED,
                            scope=AuditScope.ORGANIZATION,
                            target_id=user.pk,
                            changes={
                                "is_staff": user.is_staff,
                                "is_superuser": user.is_superuser,
                            },
                            metadata={
                                "source": "create_user_cli",
                                "email": user.email,
                                **_os_invoker(),
                            },
                        )
        except ValidationError as exc:
            raise CommandError("\n".join(exc.messages)) from None

        self.stdout.write(
            self.style.SUCCESS(f"User '{user.email}' created successfully.")
        )
        self.stdout.write("You can now log in at your instance URL.")
