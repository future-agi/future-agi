"""Controlled rollout of the hosted Omega products (READINESS 3.13, 1.10a)."""

from __future__ import annotations

import logging
import os

from django.apps import AppConfig
from django.conf import settings
from django.db import DatabaseError
from django.db.models.signals import post_migrate

logger = logging.getLogger(__name__)


def _seed_selfhost_defaults_post_migrate(sender, **kwargs) -> None:
    """Idempotently seed GA rollout rows on self-hosted deployments after migrate."""
    if getattr(settings, "TESTING", False) and not os.getenv(
        "OMEGA_SELFHOST_SEED_ON_TEST_MIGRATE"
    ):
        return
    from omega_rollout.service import seed_selfhost_defaults

    try:
        seed_selfhost_defaults()
    except DatabaseError:
        logger.debug("omega_rollout_post_migrate_seed_skipped", exc_info=True)


class OmegaRolloutConfig(AppConfig):
    name = "omega_rollout"
    label = "omega_rollout"
    verbose_name = "Omega rollout"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        post_migrate.connect(_seed_selfhost_defaults_post_migrate, sender=self)
