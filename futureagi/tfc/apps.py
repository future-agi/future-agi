from django.apps import AppConfig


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
        from tfc.db.fast_migrate import install_fast_migrate
        from tfc.utils import signals  # noqa: F401
        from tfc.utils.path_redaction import install_request_log_filter

        # Django's own request log lines carry the path; some links put a
        # token in it. Logging is configured by now, so attach the filter.
        install_request_log_filter()
        install_fast_migrate()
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
