"""Tests that composite eval PATCH edits keep omitted child weights and configs."""

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)

pytestmark = pytest.mark.django_db

CREATE_URL = "/model-hub/eval-templates/create-composite/"


def _detail_url(composite_id):
    return f"/model-hub/eval-templates/{composite_id}/composite/"


def _make_child(organization, workspace, name, output="Pass/Fail"):
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": output},
        eval_tags=["llm"],
        visible_ui=True,
    )


@pytest.fixture
def child_eval_a(organization, workspace):
    return _make_child(organization, workspace, "patch-child-alpha")


@pytest.fixture
def child_eval_b(organization, workspace):
    return _make_child(organization, workspace, "patch-child-beta", output="score")


def _create_configured_composite(
    auth_client,
    name,
    child_ids,
    child_weights,
    child_configs,
):
    response = auth_client.post(
        CREATE_URL,
        {
            "name": name,
            "child_template_ids": child_ids,
            "child_weights": child_weights,
            "child_configs": child_configs,
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    return response.data["result"]["id"]


def _assert_children_state(
    auth_client,
    composite_id,
    patch_resp,
    expected_order,
    expected_weights,
    expected_configs,
):
    assert patch_resp.status_code == 200, patch_resp.data
    result = patch_resp.data["result"]
    children = result["children"]
    assert [child["child_id"] for child in children] == expected_order
    assert {
        child["child_id"]: child["weight"] for child in children
    } == expected_weights
    assert {
        child["child_id"]: child["config"] for child in children
    } == expected_configs

    links = list(
        CompositeEvalChild.objects.filter(
            parent_id=composite_id, deleted=False
        ).order_by("order")
    )
    assert [str(link.child_id) for link in links] == expected_order
    assert {str(link.child_id): link.weight for link in links} == expected_weights
    assert {str(link.child_id): link.config or {} for link in links} == expected_configs

    snapshot = EvalTemplateVersion.objects.get(
        eval_template_id=composite_id,
        version_number=result["version_number"],
    ).config_snapshot
    assert [child["child_id"] for child in snapshot["children"]] == expected_order
    assert {
        child["child_id"]: child["weight"] for child in snapshot["children"]
    } == expected_weights
    assert {
        child["child_id"]: child["config"] for child in snapshot["children"]
    } == expected_configs

    detail_resp = auth_client.get(_detail_url(composite_id))
    assert detail_resp.status_code == 200, detail_resp.data
    detail_children = detail_resp.data["result"]["children"]
    assert [child["child_id"] for child in detail_children] == expected_order
    assert {
        child["child_id"]: child["weight"] for child in detail_children
    } == expected_weights
    assert {
        child["child_id"]: child["config"] for child in detail_children
    } == expected_configs


def test_patch_omitting_one_child_weight_leaves_it_unchanged(
    auth_client, child_eval_a, child_eval_b
):
    a_id = str(child_eval_a.id)
    b_id = str(child_eval_b.id)
    initial_configs = {
        a_id: {"params": {"min_words": 5}},
        b_id: {"run_config": {"model": "gpt-4o"}},
    }
    composite_id = _create_configured_composite(
        auth_client,
        "keep-omitted-weight",
        [a_id, b_id],
        {a_id: 2.5, b_id: 3.5},
        initial_configs,
    )

    resp = auth_client.patch(
        _detail_url(composite_id),
        {
            "child_template_ids": [a_id, b_id],
            "child_weights": {a_id: 4.5},
        },
        format="json",
    )

    _assert_children_state(
        auth_client,
        composite_id,
        resp,
        expected_order=[a_id, b_id],
        expected_weights={a_id: 4.5, b_id: 3.5},
        expected_configs=initial_configs,
    )


@pytest.mark.parametrize("children_change", ["same", "reorder", "remove", "add"])
def test_patch_child_list_without_weights_or_configs_keeps_retained_values(
    auth_client, organization, workspace, child_eval_a, child_eval_b, children_change
):
    a_id = str(child_eval_a.id)
    b_id = str(child_eval_b.id)
    initial_weights = {a_id: 2.5, b_id: 0.0}
    initial_configs = {
        a_id: {"params": {"min_words": 5}},
        b_id: {"run_config": {"model": "gpt-4o"}},
    }
    composite_id = _create_configured_composite(
        auth_client,
        f"keep-retained-{children_change}",
        [a_id, b_id],
        initial_weights,
        initial_configs,
    )

    child_ids = [a_id, b_id]
    if children_change == "reorder":
        child_ids.reverse()
    elif children_change == "remove":
        child_ids.pop()
    elif children_change == "add":
        child_c = _make_child(organization, workspace, "patch-child-gamma")
        child_ids.append(str(child_c.id))

    expected_weights = {
        cid: initial_weights[cid] if cid in initial_weights else 1.0
        for cid in child_ids
    }
    expected_configs = {
        cid: initial_configs[cid] if cid in initial_configs else {}
        for cid in child_ids
    }

    resp = auth_client.patch(
        _detail_url(composite_id),
        {
            "description": "Updated child list",
            "child_template_ids": child_ids,
        },
        format="json",
    )

    _assert_children_state(
        auth_client,
        composite_id,
        resp,
        expected_order=child_ids,
        expected_weights=expected_weights,
        expected_configs=expected_configs,
    )


def test_patch_omitting_one_child_config_leaves_it_unchanged(
    auth_client, child_eval_a, child_eval_b
):
    a_id = str(child_eval_a.id)
    b_id = str(child_eval_b.id)
    initial_weights = {a_id: 2.0, b_id: 3.0}
    initial_configs = {
        a_id: {"params": {"min_words": 5}},
        b_id: {"run_config": {"model": "gpt-4o"}},
    }
    composite_id = _create_configured_composite(
        auth_client,
        "keep-omitted-config",
        [a_id, b_id],
        initial_weights,
        initial_configs,
    )

    updated_a_config = {"params": {"min_words": 12}}
    resp = auth_client.patch(
        _detail_url(composite_id),
        {
            "child_template_ids": [a_id, b_id],
            "child_configs": {a_id: updated_a_config},
        },
        format="json",
    )

    _assert_children_state(
        auth_client,
        composite_id,
        resp,
        expected_order=[a_id, b_id],
        expected_weights=initial_weights,
        expected_configs={a_id: updated_a_config, b_id: initial_configs[b_id]},
    )


def test_patch_explicit_zero_weight_and_empty_config_keep_omitted_sibling(
    auth_client, child_eval_a, child_eval_b
):
    a_id = str(child_eval_a.id)
    b_id = str(child_eval_b.id)
    composite_id = _create_configured_composite(
        auth_client,
        "explicit-clear-keep-sibling",
        [a_id, b_id],
        {a_id: 2.0, b_id: 3.5},
        {
            a_id: {"params": {"min_words": 5}},
            b_id: {"params": {"max_words": 20}},
        },
    )

    resp = auth_client.patch(
        _detail_url(composite_id),
        {
            "child_template_ids": [a_id, b_id],
            "child_weights": {a_id: 0.0},
            "child_configs": {a_id: {}},
        },
        format="json",
    )

    _assert_children_state(
        auth_client,
        composite_id,
        resp,
        expected_order=[a_id, b_id],
        expected_weights={a_id: 0.0, b_id: 3.5},
        expected_configs={a_id: {}, b_id: {"params": {"max_words": 20}}},
    )


def test_patch_null_weights_and_configs_keep_retained_values(
    auth_client, child_eval_a, child_eval_b
):
    a_id = str(child_eval_a.id)
    b_id = str(child_eval_b.id)
    initial_weights = {a_id: 2.5, b_id: 4.0}
    initial_configs = {
        a_id: {"params": {"min_words": 5}},
        b_id: {"run_config": {"model": "gpt-4o"}},
    }
    composite_id = _create_configured_composite(
        auth_client,
        "keep-on-null-maps",
        [a_id, b_id],
        initial_weights,
        initial_configs,
    )

    resp = auth_client.patch(
        _detail_url(composite_id),
        {
            "child_template_ids": [a_id, b_id],
            "child_weights": None,
            "child_configs": None,
        },
        format="json",
    )

    _assert_children_state(
        auth_client,
        composite_id,
        resp,
        expected_order=[a_id, b_id],
        expected_weights=initial_weights,
        expected_configs=initial_configs,
    )
