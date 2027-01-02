"""Tests for get_project_eval_configs — PG-native eval-config discovery."""

import pytest

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.why import RESCORE_CONFIG_KEY
from tracer.utils.helper import get_project_eval_configs


@pytest.mark.django_db
def test_returns_non_deleted_configs_for_project(project, eval_template):
    keep = CustomEvalConfig.objects.create(
        project=project, eval_template=eval_template, name="keep"
    )
    CustomEvalConfig.objects.create(
        project=project, eval_template=eval_template, name="gone", deleted=True
    )

    configs, ids = get_project_eval_configs(project.id)

    assert [c.id for c in configs] == [keep.id]
    assert ids == [str(keep.id)]


@pytest.mark.django_db
def test_leaves_out_a_rescore_copy(project, eval_template):
    """A Why re-score's pinned copy of an eval is not one of the project's
    eval columns; a config with no ``config`` at all still is."""
    keep = CustomEvalConfig.objects.create(
        project=project, eval_template=eval_template, name="keep", config=None
    )
    CustomEvalConfig.objects.create(
        project=project,
        eval_template=eval_template,
        name="keep · old v2 · re-score 1a2b3c4d",
        config={RESCORE_CONFIG_KEY: {"side": "old"}},
    )

    configs, ids = get_project_eval_configs(project.id)

    assert [c.id for c in configs] == [keep.id]
    assert ids == [str(keep.id)]


@pytest.mark.django_db
def test_excludes_other_projects_and_empty_case(project, eval_template):
    other_project = Project.objects.create(
        name="Other Project",
        organization=project.organization,
        workspace=project.workspace,
        model_type=project.model_type,
        trace_type="experiment",
    )
    CustomEvalConfig.objects.create(
        project=other_project, eval_template=eval_template, name="foreign"
    )

    configs, ids = get_project_eval_configs(project.id)

    assert configs == []
    assert ids == []
