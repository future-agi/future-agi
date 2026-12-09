"""Comparing two versions of an evaluator, scoped to the caller."""

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.tests.test_dataset_schema import _client
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenants(db, urlconf_loaded_without_workspace_context):
    mine = _tenant("version-compare-mine")
    other = _tenant("version-compare-other")
    try:
        yield mine, other, _client(mine)
    finally:
        clear_workspace_context()


def _template(tenant, name):
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=tenant["org"],
        workspace=tenant["workspace"],
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail", "required_keys": ["response"]},
        criteria="first criteria",
        model="turing_large",
        pass_threshold=0.5,
    )


def _version(tenant, template, **fields):
    return EvalTemplateVersion.objects.create_version(
        template,
        user=tenant["user"],
        organization=tenant["org"],
        workspace=tenant["workspace"],
        **fields,
    )


def _compare(client, template, a, b):
    return client.get(
        f"/model-hub/eval-templates/{template.id}/versions/compare/",
        {"a": a, "b": b},
    )


def _by_field(response):
    return {d["field"]: d for d in response.json()["result"]["diffs"]}


def _two_versions(tenant, name):
    template = _template(tenant, name)
    _version(
        tenant,
        template,
        criteria="be strict",
        model="turing_large",
        prompt_messages=[{"role": "system", "content": "judge {{response}}"}],
        pass_threshold=0.5,
        choice_scores={"Passed": 1.0, "Failed": 0.0},
        config_snapshot={"output": "Pass/Fail", "same": 1},
    )
    _version(
        tenant,
        template,
        criteria="be strict",
        model="turing_flash",
        prompt_messages=[{"role": "system", "content": "judge {{response}} twice"}],
        pass_threshold=0.8,
        choice_scores={"Passed": 1.0, "Failed": 0.25},
        config_snapshot={"output": "Pass/Fail", "same": 1, "extra": "x" * 900},
    )
    return template


def test_the_version_compare_route_is_served(tenants):
    mine, _other, client = tenants
    template = _two_versions(mine, "compare-served")

    response = _compare(client, template, 1, 2)

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert (result["version_a"], result["version_b"]) == (1, 2)
    fields = _by_field(response)
    assert {"prompt_messages", "pass_threshold", "choice_scores"} <= set(fields)
    assert {"criteria", "model"} <= set(fields)


def test_changes_are_reported_per_field_with_structured_values(tenants):
    mine, _other, client = tenants
    template = _two_versions(mine, "compare-structured")

    fields = _by_field(_compare(client, template, 1, 2))

    assert fields["criteria"]["changed"] is False
    assert fields["model"]["changed"] is True
    assert fields["pass_threshold"]["version_a_value"] == 0.5
    assert fields["pass_threshold"]["version_b_value"] == 0.8
    assert fields["pass_threshold"]["changed"] is True
    assert fields["choice_scores"]["version_a_value"] == {"Passed": 1.0, "Failed": 0.0}
    assert fields["choice_scores"]["version_b_value"] == {"Passed": 1.0, "Failed": 0.25}
    assert fields["prompt_messages"]["version_b_value"] == [
        {"role": "system", "content": "judge {{response}} twice"}
    ]
    assert fields["prompt_messages"]["changed"] is True


def test_config_differences_are_listed_by_key_and_never_truncated(tenants):
    mine, _other, client = tenants
    template = _two_versions(mine, "compare-config")

    fields = _by_field(_compare(client, template, 1, 2))

    assert "config_snapshot" not in fields
    assert fields["config_snapshot.extra"]["version_a_value"] is None
    assert fields["config_snapshot.extra"]["version_b_value"] == "x" * 900
    assert fields["config_snapshot.extra"]["changed"] is True
    assert "config_snapshot.same" not in fields


def test_a_template_of_another_organization_is_not_found(tenants):
    mine, other, client = tenants
    own = _two_versions(mine, "compare-own-control")
    foreign = _two_versions(other, "compare-foreign")

    assert _compare(client, own, 1, 2).status_code == 200
    response = _compare(client, foreign, 1, 2)

    assert response.status_code == 404, response.content
    assert "turing_flash" not in response.content.decode()


def test_a_missing_version_is_not_found(tenants):
    mine, _other, client = tenants
    template = _two_versions(mine, "compare-missing")

    assert _compare(client, template, 1, 2).status_code == 200
    assert _compare(client, template, 1, 9).status_code == 404


@pytest.mark.parametrize(
    "params",
    [
        {"a": 1},
        {"b": 2},
        {"a": "one", "b": 2},
        {"a": 0, "b": 1},
        {"a": 1, "b": 2, "x": 3},
    ],
    ids=["no-b", "no-a", "not-a-number", "below-one", "unknown-parameter"],
)
def test_bad_query_parameters_are_a_plain_400(tenants, params):
    mine, _other, client = tenants
    template = _two_versions(mine, "compare-params")

    assert _compare(client, template, 1, 2).status_code == 200
    response = client.get(
        f"/model-hub/eval-templates/{template.id}/versions/compare/", params
    )

    assert response.status_code == 400, response.content
