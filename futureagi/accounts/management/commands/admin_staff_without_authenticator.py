from django.core.management.base import BaseCommand

from tfc.admin_site import staff_without_confirmed_totp


class Command(BaseCommand):
    help = (
        "List the active staff accounts that have no confirmed authenticator "
        "app, one per line (user id, then email), then their count. With "
        "ADMIN_REQUIRE_2FA on, the admin refuses these accounts; turn it on "
        "only when the count is 0. Reads only; changes nothing."
    )

    def handle(self, *args, **options):
        staff = staff_without_confirmed_totp().values_list("id", "email")
        count = 0
        for user_id, email in staff:
            self.stdout.write(f"{user_id} {email}")
            count += 1
        self.stdout.write(
            f"Active staff without a confirmed authenticator app: {count}"
        )
