"""The version marker is a hint; the global catalog lives on the primary."""

import pytest
from django.core.cache import cache
from django.core.management.base import CommandError

from model_hub.management.commands import seed_system_evals as seeder
from model_hub.models.evals_metric import EvalTemplate

pytestmark = pytest.mark.django_db

VERSION_KEY = "system_evals_version"
FIRST, SECOND = 900001, 900002


@pytest.fixture
def catalog(monkeypatch, settings):
    settings.CACHES = {
        **settings.CACHES,
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": __name__,
        },
    }
    cache.delete(VERSION_KEY)
    monkeypatch.setattr(
        seeder,
        "load_yaml_evals",
        lambda: [
            {
                "eval_id": FIRST,
                "name": "first_eval",
                "_track": "function",
                "config": {"output": "score"},
            },
            {"eval_id": SECOND, "name": "second_eval"},
        ],
    )
    templates = EvalTemplate.no_workspace_objects.using("default")
    return templates.filter(eval_id__in=(FIRST, SECOND))


@pytest.mark.parametrize("existing_count, expected", [(0, (2, 0, 0)), (1, (1, 1, 0))])
def test_current_marker_repairs_incomplete_catalog(catalog, existing_count, expected):
    cache.set(VERSION_KEY, seeder.SYSTEM_EVALS_VERSION)
    if existing_count:
        catalog.create(eval_id=FIRST, name="first_eval", config={"stored": True})

    assert seeder.seed_evals(dry_run=True) == expected
    assert catalog.count() == existing_count
    if existing_count:
        assert catalog.get(eval_id=FIRST).config == {"stored": True}
    assert seeder.seed_evals() == expected
    assert sorted(catalog.values_list("eval_id", flat=True)) == [FIRST, SECOND]
    assert catalog.get(eval_id=FIRST).config == {"output": "score"}
    assert seeder.seed_evals() == (0, 0, 0)


def test_newer_marker_requires_matching_seeder_only_if_incomplete(catalog):
    newer_version = seeder.SYSTEM_EVALS_VERSION + 1
    cache.set(VERSION_KEY, newer_version)
    catalog.create(eval_id=FIRST, name="first_eval", config={"newer": True})
    for dry_run in (True, False):
        with pytest.raises(CommandError, match="matching seeder"):
            seeder.seed_evals(dry_run=dry_run)
        assert cache.get(VERSION_KEY) == newer_version
        assert catalog.get().config == {"newer": True}

    catalog.create(eval_id=SECOND, name="second_eval")
    assert seeder.seed_evals() == (0, 0, 0)
    assert cache.get(VERSION_KEY) == newer_version
    assert catalog.get(eval_id=FIRST).config == {"newer": True}


class _TemplateReadRouter:
    def db_for_read(self, model, **hints):
        if model is EvalTemplate:
            return "replica"
        return None


def test_absent_marker_refreshes_and_both_lookups_use_primary(catalog, settings):
    catalog.create(eval_id=FIRST, name="old_name")
    settings.DATABASE_ROUTERS = [_TemplateReadRouter()]

    assert seeder.seed_evals(dry_run=True) == (1, 1, 0)
    assert cache.get(VERSION_KEY) is None
    assert catalog.get().name == "old_name"
    assert seeder.seed_evals() == (1, 1, 0)
    assert cache.get(VERSION_KEY) == seeder.SYSTEM_EVALS_VERSION
    assert catalog.get(eval_id=FIRST).name == "first_eval"
    assert seeder.seed_evals() == (0, 0, 0)


@pytest.mark.parametrize("force", [False, True])
def test_scoped_template_with_missing_id_is_preserved(catalog, workspace, force):
    assert seeder.seed_evals(force=True) == (2, 0, 0)
    catalog.filter(eval_id=SECOND).update(deleted=True)
    tenant = catalog.create(
        eval_id=SECOND,
        name="tenant_eval",
        owner="user",
        organization_id=workspace.organization_id,
        workspace=workspace,
        config={"stored": True},
    )

    assert seeder.seed_evals(force=force) == (1, 0, 1)
    restored = catalog.get(
        eval_id=SECOND, owner="system", organization_id=None, workspace_id=None
    )
    assert restored.pk != tenant.pk
    assert restored.name == "second_eval"
    tenant.refresh_from_db()
    assert tenant.owner == "user"
    assert tenant.organization_id == workspace.organization_id
    assert tenant.workspace_id == workspace.pk
    assert tenant.config == {"stored": True}
    assert seeder.seed_evals() == (0, 0, 0)
