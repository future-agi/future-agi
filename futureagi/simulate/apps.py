from django.apps import AppConfig
from django.db.models.signals import pre_migrate


class SimulateConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "simulate"
    verbose_name = "Simulate"

    def ready(self):
        """
        Initialize the test executor service when Django starts
        This method is called when Django is ready to serve requests
        """
        from agentcc.services.gateway_extensions import (
            register_key_source,
            register_log_claimer,
        )
        from simulate import signals  # noqa: F401
        from simulate.migration_preconditions import scrub_calls_before_0186

        # 0186 alone would leave a ClickHouse mirror without the calls' long values.
        pre_migrate.connect(
            scrub_calls_before_0186,
            sender=self,
            dispatch_uid="simulate_scrub_calls_before_0186",
        )

        # Metered hosted authoring: its scoped gateway keys join the gateway's bulk key
        # pull, and its usage records leave each gateway log batch before ordinary
        # ingestion. Registered here so the agentcc app does not import simulate.
        register_key_source("harness_authoring", _authoring_keys)
        register_log_claimer("harness_authoring", _claim_authoring_logs)


# Imported on first use, not at start-up: the meter pulls in the hosted harness services.
def _authoring_keys():
    from simulate.services.harness_authoring_meter import loadable_keys

    return loadable_keys()


def _claim_authoring_logs(logs):
    from simulate.services.harness_authoring_meter import ingest_authoring_logs

    return ingest_authoring_logs(logs)
