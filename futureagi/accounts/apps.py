from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"

    def ready(self):
        from accounts.services.hard_erase import install_hard_erase_guard

        install_hard_erase_guard()
        import accounts.signals.membership_signals  # noqa: F401
        import accounts.signals.user_signals  # noqa: F401
