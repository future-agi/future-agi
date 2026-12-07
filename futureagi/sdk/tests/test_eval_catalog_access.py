"""GET /sdk/api/v1/get-evals/ lists built-in and caller-workspace templates only."""

from types import SimpleNamespace

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization, OrgApiKey, Workspace
from model_hub.models.evals_metric import EvalTemplate
from sdk.serializers.evaluations import ConfigureEvaluationsSerializer
from sdk.views.evaluations import GetEvalsView
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


@pytest.fixture
def catalog_templates(user, workspace):
    clear_workspace_context()
    other_org = Organization.objects.create(name="other-catalog-org")
    sibling = Workspace.objects.create(
        name="catalog-sibling", organization=user.organization, created_by=user
    )
    other_ws = Workspace.objects.create(
        name="catalog-other-org", organization=other_org, created_by=user
    )
    templates = {}
    for index, (name, org, ws, owner, deleted) in enumerate(
        [
            ("own", user.organization, workspace, "user", False),
            ("legacy", user.organization, None, "user", False),
            ("builtin", None, None, "system", False),
            ("sibling", user.organization, sibling, "user", False),
            ("other_org", other_org, other_ws, "user", False),
            ("other_org_system", other_org, None, "system", False),
            ("orgless_user", None, None, "user", False),
            ("deleted", user.organization, workspace, "user", True),
            ("deleted_builtin", None, None, "system", True),
            ("system_with_workspace", None, sibling, "system", False),
        ]
    ):
        templates[name] = EvalTemplate.no_workspace_objects.create(
            name=f"catalog-{name}",
            organization=org,
            workspace=ws,
            owner=owner,
            eval_id=9876200 + index,
            config={"required_keys": ["output"]},
            criteria=f"synthetic catalog criteria {name}",
            deleted=deleted,
        )
    set_workspace_context(
        workspace=workspace, organization=user.organization, user=user
    )
    return templates


@pytest.fixture
def key_client(user, workspace):
    key = OrgApiKey.objects.create(
        organization=user.organization,
        workspace=workspace,
        user=user,
        api_key="catalog-test-public",
        secret_key="catalog-test-secret",
        type="user",
        enabled=True,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _listed_names(response):
    assert response.status_code == 200
    return {item["name"] for item in response.json()["result"]}


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["own", "legacy", "builtin"])
def test_catalog_lists_own_and_built_in_templates(key_client, catalog_templates, name):
    names = _listed_names(key_client.get("/sdk/api/v1/get-evals/"))
    assert catalog_templates[name].name in names


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name",
    [
        "sibling",
        "other_org",
        "other_org_system",
        "orgless_user",
        "deleted",
        "deleted_builtin",
        "system_with_workspace",
    ],
)
def test_catalog_omits_templates_outside_caller_scope(
    key_client, catalog_templates, name
):
    response = key_client.get("/sdk/api/v1/get-evals/")
    assert catalog_templates[name].name not in _listed_names(response)
    assert catalog_templates[name].criteria not in response.content.decode()


@pytest.mark.django_db
def test_catalog_without_workspace_lists_built_in_only(user, catalog_templates):
    request = SimpleNamespace(user=user, organization=user.organization, workspace=None)
    response = GetEvalsView().get(request)
    names = {item["name"] for item in response.data["result"]}
    assert catalog_templates["builtin"].name in names
    assert catalog_templates["own"].name not in names
    assert catalog_templates["legacy"].name not in names


@pytest.mark.django_db
def test_catalog_with_workspace_of_another_org_lists_built_in_only(
    user, catalog_templates
):
    request = SimpleNamespace(
        user=user,
        organization=user.organization,
        workspace=catalog_templates["other_org"].workspace,
    )
    response = GetEvalsView().get(request)
    names = {item["name"] for item in response.data["result"]}
    assert catalog_templates["builtin"].name in names
    assert catalog_templates["own"].name not in names
    assert catalog_templates["other_org"].name not in names


@pytest.mark.django_db
def test_catalog_from_sibling_workspace_lists_organization_level_rows(
    user, catalog_templates
):
    sibling = catalog_templates["sibling"].workspace
    request = SimpleNamespace(
        user=user, organization=user.organization, workspace=sibling
    )
    response = GetEvalsView().get(request)
    names = {item["name"] for item in response.data["result"]}
    assert catalog_templates["sibling"].name in names
    assert catalog_templates["builtin"].name in names
    # Organization-level rows (no workspace) are shared by every workspace.
    assert catalog_templates["legacy"].name in names
    assert catalog_templates["own"].name not in names
    assert catalog_templates["other_org_system"].name not in names


@pytest.mark.django_db
def test_run_by_name_from_sibling_workspace_follows_the_catalog(
    user, catalog_templates
):
    sibling = catalog_templates["sibling"].workspace
    request = SimpleNamespace(
        user=user, organization=user.organization, workspace=sibling
    )
    listed = {item["name"] for item in GetEvalsView().get(request).data["result"]}

    def by_name(name):
        serializer = ConfigureEvaluationsSerializer(
            data={"eval_templates": name, "inputs": {"output": "synthetic"}},
            context={"request": request},
        )
        return serializer.is_valid(), serializer

    legacy = catalog_templates["legacy"]
    assert legacy.name in listed
    valid, serializer = by_name(legacy.name)
    assert valid, serializer.errors
    assert serializer.eval_template.id == legacy.id
    # Another organization's rows are neither listed nor run.
    for key in ("other_org_system", "other_org"):
        assert catalog_templates[key].name not in listed
        valid, serializer = by_name(catalog_templates[key].name)
        assert not valid
        assert "not found" in str(serializer.errors)


@pytest.mark.django_db
def test_run_by_name_prefers_the_workspace_row_over_same_name_org_rows(
    user, workspace, catalog_templates
):
    shared = "catalog-shared-name"
    keys = ("own", "legacy", "builtin", "other_org", "other_org_system")
    EvalTemplate.no_workspace_objects.filter(
        id__in=[catalog_templates[key].id for key in keys]
    ).update(name=shared)

    def by_name(caller_workspace):
        request = SimpleNamespace(
            user=user, organization=user.organization, workspace=caller_workspace
        )
        serializer = ConfigureEvaluationsSerializer(
            data={"eval_templates": shared, "inputs": {"output": "synthetic"}},
            context={"request": request},
        )
        assert serializer.is_valid(), serializer.errors
        return serializer.eval_template.id

    # The caller's workspace row wins over the org-level and built-in rows.
    assert by_name(workspace) == catalog_templates["own"].id
    # From a sibling workspace the "own" row is hidden: the org-level row wins.
    sibling = catalog_templates["sibling"].workspace
    assert by_name(sibling) == catalog_templates["legacy"].id
    # With no workspace only built-in rows are visible.
    assert by_name(None) == catalog_templates["builtin"].id
