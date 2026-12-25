import structlog
from django.apps import AppConfig
from django.db import DatabaseError
from django.db.models.signals import post_migrate, pre_migrate

logger = structlog.get_logger(__name__)


class UsageConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "ee.usage"
    label = "usage"

    def ready(self):
        """
        Register signal handlers when the app is ready.
        """
        post_migrate.connect(self.create_usage_entries_after_migrate, sender=self)

        from ee.usage.migration_preconditions import dedupe_before_unique_defaults

        # Duplicate live plan defaults would fail 0043's partial unique index.
        pre_migrate.connect(
            dedupe_before_unique_defaults,
            sender=self,
            dispatch_uid="usage_dedupe_before_unique_defaults",
        )

        from ee.usage.signals import connect_signals

        connect_signals()

        from ee.usage.services.sandbox_job_limit import (
            register_sandbox_job_limit_resolver,
        )

        register_sandbox_job_limit_resolver()

        from ee.usage.services.mcp_usage_ingest import (
            register_mcp_usage_ingest_port_ee,
        )

        register_mcp_usage_ingest_port_ee()

        from ee.usage.services import rating
        from ee.usage.services.managed_routing import register_managed_routing

        rating.check_unconfirmed_flag()
        rating.check_catalog_at_start()

        reason = register_managed_routing()
        state = "on" if reason == "ready" else "off"
        msg = f"managed_routing={state} reason={reason}"
        logger.info(msg)

    def create_usage_entries_after_migrate(self, sender, **kwargs):
        """Create usage entries and grandfather existing SAML orgs after migrations."""
        from ee.usage.utils.usage_entries import create_usage_entries

        try:
            create_usage_entries()
            logger.info("Usage entries created successfully after migration")
        except (DatabaseError, RuntimeError, ValueError) as e:
            logger.exception(
                f"Failed to create usage entries after migration: {str(e)}"
            )

        try:
            from ee.usage.services.saml_grandfather import (
                grandfather_saml_sso_organizations,
            )

            grandfather_saml_sso_organizations()
        except (DatabaseError, RuntimeError, ValueError) as e:
            logger.exception(
                "saml_grandfather_after_migrate_failed",
                error=str(e),
            )
