import structlog
from django.apps import AppConfig
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError


def _encrypt_monitor_webhooks_after_migrate(sender, using="default", **kwargs):
    """Backfill plaintext UserAlertMonitor webhook URLs after migrate when rollout-safe.

    During hosted/Helm rolling pre-upgrade (``expand`` phase), old pods may still be
    serving traffic and cannot decrypt ``enc:v1:`` ciphertext; monitor webhook
    encryption is deferred to ``post-rollout`` or standalone ``all`` upgrades.
    """
    from tfc.management.commands.reconcile_oss_upgrade_data import (
        default_reconcile_phase,
    )
    from tracer.models.monitor import backfill_encrypted_monitor_webhooks

    if default_reconcile_phase() not in ("all", "post-rollout"):
        return

    try:
        updated = backfill_encrypted_monitor_webhooks(using=using)
        if updated:
            structlog.get_logger(__name__).info(
                "encrypted_legacy_monitor_webhooks", updated=updated
            )
    except (DatabaseError, ImproperlyConfigured, ValueError):
        structlog.get_logger(__name__).exception(
            "encrypt_legacy_monitor_webhooks_failed"
        )


class SdkConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "tracer"
    _warned_unset_id_token_secret = False

    def ready(self):
        # Import all model modules so Django discovers them.
        # Required for cross-app FK resolution (model_hub → tracer).
        from django.db.models.signals import post_migrate, post_save

        from accounts.models.workspace import Workspace
        from tracer.models import (
            attachment,  # noqa: F401
            attachment_recording,  # noqa: F401
            custom_eval_config,  # noqa: F401
            dashboard,  # noqa: F401
            derived_metric,  # noqa: F401
            eval_ci_cd,  # noqa: F401
            eval_sampling,  # noqa: F401
            eval_task,  # noqa: F401
            external_eval_config,  # noqa: F401
            feed_alert,  # noqa: F401
            feed_escalation,  # noqa: F401
            imagine_analysis,  # noqa: F401
            insights,  # noqa: F401
            instant_eval,  # noqa: F401
            metric_pg_revision,  # noqa: F401
            metric_source_intent,  # noqa: F401
            monitor,  # noqa: F401
            observability_provider,  # noqa: F401
            observation_span,  # noqa: F401
            project,  # noqa: F401
            project_version,  # noqa: F401
            replay_session,  # noqa: F401
            saved_view,  # noqa: F401
            shared_link,  # noqa: F401
            span_notes,  # noqa: F401
            sql_query,  # noqa: F401
            topics,  # noqa: F401
            trace,  # noqa: F401
            trace_annotation,  # noqa: F401
            trace_error_analysis,  # noqa: F401
            trace_error_analysis_task,  # noqa: F401
            trace_grouping,  # noqa: F401
            trace_investigation,  # noqa: F401
            trace_scan,  # noqa: F401
            trace_session,  # noqa: F401
            why,  # noqa: F401
        )
        from tracer.services.feed_escalation_settings import provision_policy

        post_save.connect(
            provision_policy,
            sender=Workspace,
            dispatch_uid="tracer.feed_escalation_policy",
            weak=False,
        )
        post_migrate.connect(
            _encrypt_monitor_webhooks_after_migrate,
            sender=self,
            dispatch_uid="tracer.encrypt_monitor_webhooks_after_migrate",
            weak=False,
        )

        from tracer.utils.pii_settings import invalidate_pii_cache_on_workspace_save

        # Which workspace is the active default one decides the PII setting of
        # batches and projects without a workspace.
        post_save.connect(
            invalidate_pii_cache_on_workspace_save,
            sender=Workspace,
            dispatch_uid="tracer.pii_settings_workspace_flags",
            weak=False,
        )

        from tracer.services.derived_metrics.deletion_protocol import (
            register_deletion_hooks,
        )

        register_deletion_hooks()

        if not settings.ID_TOKEN_SECRET and settings.FI_REQUIRE_ID_TOKEN_SECRET:
            raise ImproperlyConfigured(
                "ID_TOKEN_SECRET is required (FI_REQUIRE_ID_TOKEN_SECRET is true) "
                "but is empty."
            )
        if not settings.ID_TOKEN_SECRET and not self._warned_unset_id_token_secret:
            structlog.get_logger(__name__).warning(
                "ID_TOKEN_SECRET is unset; plain entity tokens will be used."
            )
            self._warned_unset_id_token_secret = True

        if getattr(settings, "FI_ATTACHMENTS_ENABLED", False):
            from tracer.services.attachments.cache_config import verify_admission_cache

            # Shared admission is a process prerequisite, storage is not. Each new
            # admission calls require_new_admission; historical work resolves its
            # persisted binding only after selecting its owner. Invalid default B
            # must not prevent an enabled worker from erasing historical binding A.
            verify_admission_cache(settings)
