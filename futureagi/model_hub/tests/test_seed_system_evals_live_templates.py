"""The system_evals_version cache marker is only a cache. A database restored
or rebuilt behind a cache that kept its marker has no live system templates,
so seed_evals must seed the catalog again instead of trusting the marker."""

import pytest
from django.core.cache import cache

from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    seed_evals,
)
from model_hub.models.evals_metric import EvalTemplate


def _system_templates():
    return EvalTemplate.no_workspace_objects.filter(owner="system")


@pytest.fixture
def restore_version_marker():
    previous = cache.get("system_evals_version")
    yield
    if previous is None:
        cache.delete("system_evals_version")
    else:
        cache.set("system_evals_version", previous, timeout=None)


@pytest.mark.django_db
def test_current_marker_without_live_templates_reseeds(restore_version_marker):
    # Marker is current but every system template is gone (restored database
    # behind a surviving cache). The seeder must not trust the marker alone.
    _system_templates().update(deleted=True)
    cache.set("system_evals_version", SYSTEM_EVALS_VERSION, timeout=None)

    created, updated, skipped = seed_evals()

    assert _system_templates().exists()
    assert created + updated > 0
    assert cache.get("system_evals_version") == SYSTEM_EVALS_VERSION


@pytest.mark.django_db
def test_current_marker_with_live_templates_skips(restore_version_marker):
    EvalTemplate.no_workspace_objects.create(
        name="seed-guard-live-template", owner="system", eval_id=-1
    )
    cache.set("system_evals_version", SYSTEM_EVALS_VERSION, timeout=None)

    created, updated, skipped = seed_evals()

    assert (created, updated, skipped) == (0, 0, 0)
    assert _system_templates().filter(name="seed-guard-live-template").exists()
