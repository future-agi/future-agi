from contextvars import Context

from django.apps import AppConfig
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.migrations.loader import MigrationLoader
from django.db.models.signals import post_migrate


def _sync_after_migrate(sender, using=DEFAULT_DB_ALIAS, **kwargs):
    """Sync builtin skill YAML into the DB after every migrate.

    Runs even when no falcon_ai migration was applied, so a release that only
    edits ``builtin_skills/*.yaml`` reaches existing installs. Idempotent.
    """
    if using != DEFAULT_DB_ALIAS:
        return

    # Skip until every falcon_ai migration is applied (partial or zero
    # migrate): the Skill table may be missing or older than the model.
    loader = MigrationLoader(connections[using])
    leaves = loader.graph.leaf_nodes("falcon_ai")
    if not leaves or not all(leaf in loader.applied_migrations for leaf in leaves):
        return

    from ee.falcon_ai.builtin_skills_loader import sync_builtin_skills

    # Global rows must not pick up a leaked request tenant (test flushes can
    # fire this signal with a stale context), so run with an empty one.
    Context().run(sync_builtin_skills)


class FalconAIConfig(AppConfig):
    name = "ee.falcon_ai"
    label = "falcon_ai"
    verbose_name = "Falcon AI"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        # Register EE-only ai_tools by importing them so @register_tool fires.
        from ee.falcon_ai.tools.context import delete_memory  # noqa: F401
        from ee.falcon_ai.tools.context import list_memories  # noqa: F401
        from ee.falcon_ai.tools.context import save_memory  # noqa: F401

        post_migrate.connect(
            _sync_after_migrate,
            sender=self,
            dispatch_uid="falcon_ai_sync_builtin_skills",
        )
