"""post_migrate keeps builtin skill rows in step with the YAML on disk.

Fresh databases are seeded by the data migrations. An install that already
applied them only picks up a YAML-only release if migrate itself syncs, so
these tests start from a migrated database with stale rows and send the signal
that ``migrate`` sends when it has nothing to apply.
"""

import pytest
from django.apps import apps as django_apps
from django.db.models.signals import post_migrate

from accounts.models.organization import Organization
from ee.falcon_ai.builtin_skills_loader import load_builtin_skills
from ee.falcon_ai.models import Skill
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db


def _send_post_migrate():
    config = django_apps.get_app_config("falcon_ai")
    post_migrate.send(
        sender=config,
        app_config=config,
        verbosity=0,
        interactive=False,
        using="default",
        apps=django_apps,
        plan=[],
    )


def _global_skill(slug, **fields):
    defaults = {
        "name": slug,
        "description": "d",
        "instructions": "stale instructions",
        "tool_names": ["stale_tool"],
        "is_builtin": True,
        "is_active": True,
        "workspace": None,
    }
    defaults.update(fields)
    skill, _ = Skill.objects.update_or_create(
        organization=None, slug=slug, defaults=defaults
    )
    return skill


def test_stale_builtin_is_resynced_from_yaml():
    expected = next(s for s in load_builtin_skills() if s["slug"] == "debug-traces")
    _global_skill("debug-traces")

    _send_post_migrate()

    row = Skill.objects.get(slug="debug-traces", organization__isnull=True)
    assert row.instructions == expected["instructions"]
    assert row.tool_names == expected["tool_names"]
    assert row.is_active is True


def test_builtin_without_yaml_is_deactivated_not_deleted():
    _global_skill("zz-removed-builtin")

    _send_post_migrate()

    row = Skill.objects.get(slug="zz-removed-builtin", organization__isnull=True)
    assert row.is_active is False


def test_sync_ignores_a_leaked_tenant_context(organization, workspace):
    expected = next(s for s in load_builtin_skills() if s["slug"] == "debug-traces")
    # The user fixture leaves its context set; the save signals would stamp
    # that tenant onto the global row, so build it with no context.
    clear_workspace_context()
    _global_skill("debug-traces")

    # A leaked workspace makes the default manager miss the global row.
    set_workspace_context(workspace=workspace, organization=organization)
    try:
        _send_post_migrate()
    finally:
        clear_workspace_context()

    rows = Skill.no_workspace_objects.filter(slug="debug-traces", is_builtin=True)
    assert rows.count() == 1
    row = rows.get()
    assert row.organization_id is None
    assert row.workspace_id is None
    assert row.instructions == expected["instructions"]


def test_retired_slug_used_by_a_custom_skill_stays_inactive_and_custom_is_kept():
    _global_skill("zz-retired-builtin", is_active=False)
    # Proves the sync ran in this test, so the checks below are not vacuous.
    _global_skill("debug-traces")
    org = Organization.objects.create(name="Synthetic skill sync org")
    custom = Skill.objects.create(
        organization=org,
        slug="zz-retired-builtin",
        name="Custom",
        description="Authored by the organization.",
        instructions="custom instructions",
        tool_names=["list_datasets"],
        is_builtin=False,
        is_active=True,
        workspace=None,
    )

    _send_post_migrate()

    retired = Skill.objects.get(slug="zz-retired-builtin", organization__isnull=True)
    assert retired.is_active is False
    synced = Skill.objects.get(slug="debug-traces", organization__isnull=True)
    assert synced.instructions != "stale instructions"
    custom.refresh_from_db()
    assert custom.is_active is True
    assert custom.instructions == "custom instructions"
    assert custom.tool_names == ["list_datasets"]
