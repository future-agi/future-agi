import getpass

from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = (
        "Set a new password for an existing account. Recovery path for "
        "self-hosted deployments with no mail delivery configured."
    )

    def add_arguments(self, parser):
        parser.add_argument("--email", help="Account email address")
        parser.add_argument("--password", help="New password (omit to be prompted)")
        parser.add_argument(
            "--activate",
            action="store_true",
            default=False,
            help="Reactivate an inactive account while resetting its password",
        )

    def handle(self, *args, **options):
        from accounts.management.commands.create_user import _os_invoker
        from accounts.models import User
        from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
        from accounts.models.auth_token import AuthToken, AuthTokenType
        from accounts.services.two_factor_challenge import invalidate_challenges
        from sockets.membership import revalidate_user_sockets

        email = (options["email"] or input("Email: ")).strip().lower()
        password = options["password"] or getpass.getpass("New password: ")
        activate = bool(options.get("activate"))

        if not email or not password:
            raise CommandError("Email and password are both required.")

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            raise CommandError(f"No account found for '{email}'.")

        reactivated = False
        with transaction.atomic():
            user = User.objects.select_for_update(no_key=True).get(pk=user.pk)

            try:
                validate_password(password, user)
            except ValidationError as exc:
                raise CommandError("\n".join(exc.messages)) from exc

            invalidate_challenges(user)

            user.password = make_password(password)
            update_fields = ["password"]
            if activate and not user.is_active:
                user.is_active = True
                update_fields.append("is_active")
                reactivated = True
            user.save(update_fields=update_fields)

            refresh_ids = list(
                AuthToken.objects.filter(
                    user=user, is_active=True, auth_type=AuthTokenType.REFRESH.value
                ).values_list("id", flat=True)
            )
            AuthToken.objects.filter(id__in=refresh_ids).update(is_active=False)

            access_ids = list(
                AuthToken.objects.filter(
                    user=user, is_active=True, auth_type=AuthTokenType.ACCESS.value
                ).values_list("id", flat=True)
            )
            AuthToken.objects.filter(id__in=access_ids).update(is_active=False)

            if user.organization_id is not None:
                AuditLog.objects.create(
                    organization_id=user.organization_id,
                    actor=None,
                    action=AuditAction.USER_PASSWORD_RESET,
                    scope=AuditScope.ORGANIZATION,
                    target_id=user.pk,
                    changes={
                        "password_reset": True,
                        "reactivated": reactivated,
                        "refresh_tokens_revoked": len(refresh_ids),
                        "access_tokens_revoked": len(access_ids),
                    },
                    metadata={
                        "source": "reset_password_cli",
                        "email": user.email,
                        **_os_invoker(),
                    },
                )

            # Sockets opened with these tokens close once this commits.
            revalidate_user_sockets(user.pk)

        try:
            for refresh_id in refresh_ids:
                cache.delete(f"refresh_token_{refresh_id}")
            for access_id in access_ids:
                cache.delete(f"access_token_{access_id}")
            invalidate_challenges(user)
        except Exception:
            pass

        self.stdout.write(self.style.SUCCESS(f"Password updated for '{user.email}'."))
        if reactivated:
            self.stdout.write("Account reactivated (--activate).")
        elif not user.is_active:
            self.stdout.write(
                "Account remains inactive (pass --activate to reactivate)."
            )
        self.stdout.write(
            f"Existing sessions have been signed out "
            f"({len(refresh_ids)} refresh, {len(access_ids)} access tokens revoked)."
        )
