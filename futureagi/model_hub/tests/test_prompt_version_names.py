"""Prompt versions may carry any name; only "v" plus a number has a number."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from model_hub.models.experiments import ExperimentRun
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.prompt_service import get_next_version_number
from model_hub.tests.test_native_run_binding import bind, make_native_world

pytestmark = pytest.mark.django_db

LIST = "/model-hub/prompt-executions/"
TEMPLATES = "/model-hub/prompt-templates/"
OTHER_NAMES = [
    "v2.4",
    "iterate-0b9e6f0e-5a3c-4d0f-9f63-2f6f3f1f7a11",
    "latest",
    "v",
    "",
    "v" + "9" * 40,
    "x7",
]


def _prompt(organization, workspace, name="Support prompt"):
    return PromptTemplate.no_workspace_objects.create(
        name=name, organization=organization, workspace=workspace
    )


def _version(template, name, *, age=0, **fields):
    """A version whose model is its own name, created ``age`` minutes ago."""
    version = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version=name,
        prompt_config_snapshot={
            "messages": [{"role": "user", "content": "Hello"}],
            "configuration": {
                "model": f"model-{name}",
                "model_detail": {"type": "chat"},
            },
        },
        variable_names={},
        **fields,
    )
    PromptVersion.no_workspace_objects.filter(pk=version.pk).update(
        created_at=timezone.now() - timedelta(minutes=age)
    )
    return version


def _listed(client, **params):
    response = client.get(LIST, params)
    assert response.status_code == 200, response.content
    return {row["name"]: row.get("model") for row in response.json()["results"]}


def _version_names(client, template, **params):
    response = client.get(f"{TEMPLATES}{template.id}/versions/", params)
    assert response.status_code == 200, response.content
    return [row["template_version"] for row in response.json()["results"]]


@pytest.mark.parametrize("params", [{}, {"send_all": "true"}])
@pytest.mark.parametrize("name", OTHER_NAMES)
def test_the_prompt_list_reads_with_any_version_name(
    auth_client, organization, workspace, name, params
):
    _version(_prompt(organization, workspace, "Plain"), "v1")
    named = _prompt(organization, workspace, "Named")
    _version(named, "v1", age=9)
    _version(named, name)
    only = _prompt(organization, workspace, "Only")
    _version(only, name)

    assert _listed(auth_client, **params) == {
        "Plain": "model-v1",
        "Named": "model-v1",
        "Only": f"model-{name}",
    }


def test_the_list_shows_the_default_version_and_else_the_highest_number(
    auth_client, organization, workspace
):
    chosen = _prompt(organization, workspace, "Chosen")
    _version(chosen, "v1", is_default=True)
    _version(chosen, "v2")
    named = _prompt(organization, workspace, "Named default")
    _version(named, "v2")
    _version(named, "v2.4", is_default=True)
    highest = _prompt(organization, workspace, "Highest")
    for name in ("v10", "v9", "v2"):
        _version(highest, name)

    assert _listed(auth_client) == {
        "Chosen": "model-v1",
        "Named default": "model-v2.4",
        "Highest": "model-v10",
    }


def test_versions_list_numbers_first_then_other_names_newest_first(
    auth_client, organization, workspace
):
    template = _prompt(organization, workspace)
    for age, name in enumerate(["iterate-b", "v2", "v2.4", "v10", "iterate-a", "v9"]):
        _version(template, name, age=age)

    expected = ["v10", "v9", "v2", "iterate-b", "v2.4", "iterate-a"]
    assert _version_names(auth_client, template) == expected
    assert _version_names(auth_client, template, limit=2, page=2) == expected[2:4]


@pytest.mark.parametrize("name", OTHER_NAMES)
def test_a_new_draft_continues_the_numbered_versions(
    auth_client, organization, workspace, name
):
    template = _prompt(organization, workspace)
    _version(template, "v1", age=9)
    _version(template, "v2", age=8)
    _version(template, name)

    offered = auth_client.get(f"{TEMPLATES}{template.id}/get-next-version/")
    assert offered.json()["result"] == {"next_version": "v3"}
    assert get_next_version_number(template.id, organization.id) == 3

    draft = {
        "prompt_config": [{"messages": [], "configuration": {}}],
        "variable_names": {},
        "evaluation_configs": [],
    }
    response = auth_client.post(
        f"{TEMPLATES}{template.id}/add-new-draft/",
        {"new_prompts": [draft, draft]},
        format="json",
    )
    assert response.status_code == 200, response.content
    created = [row["template_version"] for row in response.json()["result"]]
    assert created == ["v3", "v4"]


def test_the_next_number_is_one_without_numbered_versions(organization, workspace):
    template = _prompt(organization, workspace)
    assert get_next_version_number(template.id, organization.id) == 1
    _version(template, "v2.4")
    assert get_next_version_number(template.id, organization.id) == 1


def test_other_prompts_and_organizations_do_not_move_the_next_number(
    organization, workspace
):
    template = _prompt(organization, workspace)
    _version(template, "v1")
    _version(_prompt(organization, workspace, "Other"), "v7")

    assert get_next_version_number(template.id, organization.id) == 2
    foreign = Organization.objects.create(name="Another organization")
    assert get_next_version_number(template.id, foreign.id) == 1


def test_prompts_read_and_continue_after_an_experiment_iteration(
    auth_client, organization, workspace, user, prompt_version
):
    """The changed prompt of an iteration is a version of the same prompt."""
    world = make_native_world(organization, workspace, user, prompt_version)
    parent = bind(world)
    ExperimentRun.no_workspace_objects.filter(pk=parent.pk).update(
        status=ExperimentRun.Status.COMPLETED, completed_at=timezone.now()
    )
    with patch("model_hub.views.experiment_iterate.admit_submission"):
        response = auth_client.post(
            f"/model-hub/experiments/v2/{world['experiment'].id}/runs/",
            {
                "parent_run_id": str(parent.pk),
                "kind": "iteration",
                "changes": [
                    {"axis": "prompt", "field": "messages.0", "value": "Hello again"}
                ],
                "scope": {"type": "all"},
                "trials": 1,
                "carry_over": False,
            },
            format="json",
        )
    assert response.status_code == 200, response.content

    template = prompt_version.original_template
    assert list(_listed(auth_client)) == [template.name]
    first, iteration = _version_names(auth_client, template)
    assert first == "v1"
    assert iteration.startswith("iterate-")
    assert get_next_version_number(template.id, organization.id) == 2
