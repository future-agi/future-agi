from django.apps import AppConfig
from django.contrib.admin.apps import AdminConfig


class TfcAdminConfig(AdminConfig):
    """``django.contrib.admin``, serving the project's own admin site.

    Listed in INSTALLED_APPS in place of ``django.contrib.admin``: same app
    name, label and templates. ``admin.site`` becomes a ``TfcAdminSite``, so
    every ``admin.site.register`` / ``@admin.register`` lands on the site the
    URLconf serves.
    """

    default_site = "tfc.admin_site.TfcAdminSite"


class TfcConfig(AppConfig):
    name = "tfc"
    verbose_name = "TFC"

    def ready(self):
        """
        Called when Django is fully loaded.

        This is the proper place to import signal handlers.
        """
        # Import signals to register them
        # This must be done here, not in __init__.py, to avoid
        # importing Django before it's configured.
        from tfc.utils import signals  # noqa: F401
        from tfc.utils.path_redaction import install_request_log_filter

        # Django's own request log lines carry the path; some links put a
        # token in it. Logging is configured by now, so attach the filter.
        install_request_log_filter()
        self._check_trusted_proxy_setting()

    @staticmethod
    def _check_trusted_proxy_setting():
        import structlog
        from django.conf import settings

        from tfc.utils.client_ip import check_trusted_proxy_setting

        check_trusted_proxy_setting(
            getattr(settings, "CLOUD_DEPLOYMENT", ""),
            structlog.get_logger("tfc.client_ip"),
        )
