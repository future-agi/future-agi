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
        from tfc.admin_site import install_default_site
        from tfc.db.commit_hook_names import install_commit_hook_names
        from tfc.db.concurrent_indexes import install_resumable_concurrent_indexes
        from tfc.db.fast_migrate import install_fast_migrate
        from tfc.db.migration_timeouts import install_migration_timeouts
        from tfc.migration_database import install_migration_database_guard
        from tfc.utils import signals  # noqa: F401
        from tfc.utils.api_root_access import install_api_root_access
        from tfc.utils.path_redaction import install_request_log_filter

        # admin.site, which every admin.py registers on and the URLconf
        # serves, becomes the project's TfcAdminSite.
        install_default_site()
        # DRF DefaultRouter API root views inherit APIView's AllowAny default;
        # require an authenticated caller on every mounted app root.
        install_api_root_access()
        # Django's own request log lines carry the path; some links put a
        # token in it. Logging is configured by now, so attach the filter.
        install_request_log_filter()
        install_migration_database_guard()
        install_fast_migrate()
        # Each atomic migration SET LOCALs lock_timeout (also through PgBouncer).
        install_migration_timeouts()
        # Make PostgreSQL concurrent index migrations resumable after interruption.
        install_resumable_concurrent_indexes()
        # A robust on_commit hook that fails is logged, also when it is a partial.
        install_commit_hook_names()
        self._check_trusted_proxy_setting()
        self._check_default_cache_setting()
        self._check_admin_second_factor_setting()
        self._tighten_bundled_storage_policy()

    @staticmethod
    def _tighten_bundled_storage_policy():
        import os
        import sys

        if (
            (sys.argv and sys.argv[0] == "-c")
            or "pytest" in sys.modules
            or "PYTEST_CURRENT_TEST" in os.environ
            or any(
                os.path.basename(arg)
                in {
                    "-c",
                    "pytest",
                    "test",
                    "migrate",
                    "makemigrations",
                    "collectstatic",
                    "check",
                    "spectacular",
                }
                for arg in sys.argv
            )
        ):
            return
        from tfc.utils.private_storage import check_private_storage_on_startup
        from tfc.utils.storage_client import tighten_bundled_bucket_policy_on_startup

        tighten_bundled_bucket_policy_on_startup()
        check_private_storage_on_startup()

    @staticmethod
    def _check_trusted_proxy_setting():
        import structlog
        from django.conf import settings

        from tfc.utils.client_ip import check_trusted_proxy_setting

        check_trusted_proxy_setting(
            getattr(settings, "CLOUD_DEPLOYMENT", ""),
            structlog.get_logger("tfc.client_ip"),
        )

    @staticmethod
    def _check_admin_second_factor_setting():
        """With ADMIN_REQUIRE_2FA on, log how many staff cannot open the admin."""
        import structlog

        from tfc.admin_site import report_staff_without_authenticator

        report_staff_without_authenticator(structlog.get_logger("tfc.admin_site"))

    @staticmethod
    def _check_default_cache_setting():
        import structlog
        from django.conf import settings

        from tfc.utils.cache_startup import check_default_cache_setting

        check_default_cache_setting(
            getattr(settings, "CACHES", {}),
            getattr(settings, "CLOUD_DEPLOYMENT", ""),
            structlog.get_logger("tfc.cache"),
        )
