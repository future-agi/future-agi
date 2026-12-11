"""The guardrail eval fixes (blank keywords, unsupported PII types) live in
YAML code bodies. The seeder only rewrites stored templates when
SYSTEM_EVALS_VERSION moves past the version a database was last seeded at,
so a database already seeded at 28 must pick the new bodies up."""

from pathlib import Path

import pytest
import yaml
from django.core.cache import cache

from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    seed_evals,
)
from model_hub.models.evals_metric import EvalTemplate

YAML_DIR = Path(__file__).resolve().parent.parent / "system_evals" / "function"
GUARDRAIL_EVALS = ("contains_any", "contains_none", "regex_pii_detection")
NEW_GUARDRAIL_EVALS = ("secret_key_detection", "prompt_injection_detection")


def _yaml_code(name):
    return yaml.safe_load((YAML_DIR / f"{name}.yaml").read_text())["config"]["code"]


def _template(name):
    return EvalTemplate.no_workspace_objects.get(name=name, owner="system")


@pytest.mark.django_db
def test_database_seeded_at_28_receives_the_guardrail_eval_bodies():
    previous = cache.get("system_evals_version")
    try:
        seed_evals(force=True)
        for name in GUARDRAIL_EVALS:
            template = _template(name)
            template.config = {**template.config, "code": "stale body"}
            template.save(update_fields=["config"])
        cache.set("system_evals_version", 28, timeout=None)

        seed_evals()

        for name in GUARDRAIL_EVALS:
            assert _template(name).config["code"] == _yaml_code(name), name
        assert cache.get("system_evals_version") == SYSTEM_EVALS_VERSION
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)


@pytest.mark.django_db
def test_previous_catalogue_version_installs_the_secret_and_injection_evals():
    # The current version added these evals; a database seeded at the previous
    # version, without them, must have them created as visible code-eval
    # templates in the catalogue.
    previous = cache.get("system_evals_version")
    try:
        seed_evals(force=True)
        # Hard delete: instance .delete() only soft-deletes, and the seeder's
        # bulk_create(ignore_conflicts=True) would then skip the leftover row.
        system_rows = EvalTemplate.all_objects.filter(
            name__in=NEW_GUARDRAIL_EVALS, owner="system"
        )
        EvalTemplate.no_workspace_objects.filter(
            name__in=NEW_GUARDRAIL_EVALS, owner="system"
        ).delete()
        assert not system_rows.exists()
        cache.set("system_evals_version", SYSTEM_EVALS_VERSION - 1, timeout=None)

        created, _updated, _unchanged = seed_evals()

        assert created == len(NEW_GUARDRAIL_EVALS)
        for name in NEW_GUARDRAIL_EVALS:
            template = _template(name)
            assert template.config["code"] == _yaml_code(name), name
            assert template.eval_type == "code", name
            assert template.visible_ui, name
        assert cache.get("system_evals_version") == SYSTEM_EVALS_VERSION
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)
