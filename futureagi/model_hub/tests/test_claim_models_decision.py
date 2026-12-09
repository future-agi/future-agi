"""Decision catalog and saved-judge boundaries through authenticated routes.

Requires the real Django/Postgres test stack and decision mapping implementation.
Not executable under a source-access policy that forbids runtime settings/EE.
Only execution dispatch is replaced: these tests do not prove provider execution.
"""

# Shared pytest fixtures are imported explicitly.
# ruff: noqa: F811
import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from model_hub.models.api_key import ApiKey
from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.tests.test_tenancy_sweep_eval_templates_r1 import (
    assert_missing_parity,
    eval_factory,  # noqa: F401
    routed,
    seed_read_payload,
    sweep_scope,  # noqa: F401
    target_space,
)

pytestmark = pytest.mark.django_db

CATALOG = "/model-hub/api/models_list/"
TEMPLATES = "/model-hub/eval-templates/"
GROUP = "openai/gpt-6-luna-decisions"
DIRECT = "decision/openai/gpt-6-luna"
ROUTER = "decision/openrouter/openai/gpt-6-luna-decisions"
MAPPING = {
    "question_type": "noul",
    "pass": {
        "criteria_true": "The input explicitly confirms the action",
        "criteria_false": "The input does not confirm the action",
    },
}
# Saving a version normalizes its snapshot without rewriting the live draft.
SAVED_MAPPING = {
    "question_type": "noul",
    "pass": {
        "criteria_true": "The input explicitly confirms the action",
        "criteria_false": "The input does not confirm the action",
    },
    "score": None,
    "choice": None,
    "revision": "jev-map-v1",
    "include_messages": False,
    "content_hash": (
        "b779cc4b9c6481a2a6a0ee55fbe9506718cbc83800db4f0c3d38cc0a9aa1de59"
    ),
}


def decision_template(factory, boundary="own", model=DIRECT):
    return factory(
        boundary,
        eval_type="llm",
        model=model,
        output_type_normalized="pass_fail",
        config={
            "model": model,
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "optional_keys": [],
            "jev_mapping": MAPPING,
        },
    )


def catalog(scope, **params):
    return routed(
        scope, "get", CATALOG, {"model_type": "decision", "limit": 100, **params}
    )


@pytest.mark.parametrize("boundary", ["own", "workspace", "organization"])
def test_catalog_readiness_uses_only_the_request_scope(sweep_scope, boundary):
    space = target_space(sweep_scope, boundary)
    synthetic = "synthetic-decision-catalog-value"
    ApiKey.objects.create(
        organization=space.organization,
        workspace=space,
        provider="openai",
        key=synthetic,
    )

    response = catalog(sweep_scope, search=GROUP)

    assert response.status_code == 200, response.data
    assert response.data["count"] == 1
    assert response.data["next"] is None
    assert response.data["previous"] is None
    assert len(response.data["results"]) == 1
    row = response.data["results"][0]
    assert row["model_name"] == GROUP
    assert row["label"] == "GPT-6 Luna Decisions"
    assert row["type"] == "decision"
    assert row["connections"] == [
        {
            "model_name": DIRECT,
            "provider": "openai",
            "label": "OpenAI",
            "is_available": boundary == "own",
        },
        {
            "model_name": ROUTER,
            "provider": "openrouter",
            "label": "OpenRouter",
            "is_available": False,
        },
    ]
    assert synthetic not in json.dumps(response.data)


def test_catalog_search_has_an_exact_empty_page(sweep_scope):
    response = catalog(sweep_scope, search="no-decision-model-matches")
    assert response.status_code == 200, response.data
    assert response.data == {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
        "total_pages": 1,
        "current_page": 1,
    }


@pytest.mark.parametrize("limit", [5001, 10001])
def test_catalog_rejects_oversized_pages(sweep_scope, limit):
    response = catalog(sweep_scope, limit=limit)
    assert response.status_code == 400, response.data
    assert str(response.data["detail"]) == (
        "The maximum page size is 5000. "
        "Fetch more pages to retrieve additional results."
    )


@pytest.mark.parametrize("boundary", ["workspace", "organization"])
@pytest.mark.parametrize("suffix", ["detail", "versions"])
def test_foreign_decision_reads_match_missing_rows(
    sweep_scope, eval_factory, boundary, suffix
):
    template = decision_template(eval_factory, boundary)
    seed_read_payload(template, sweep_scope.user, suffix)
    missing_id = uuid4()
    missing = routed(sweep_scope, "get", f"{TEMPLATES}{missing_id}/{suffix}/")
    denied = routed(sweep_scope, "get", f"{TEMPLATES}{template.pk}/{suffix}/")
    assert_missing_parity(denied, missing, template.pk, missing_id)
    assert template.criteria not in json.dumps(denied.data)


@pytest.mark.parametrize("boundary", ["workspace", "organization"])
def test_foreign_decision_updates_leave_the_template_unchanged(
    sweep_scope, eval_factory, boundary
):
    template = decision_template(eval_factory, boundary)
    missing_id = uuid4()
    body = {"instructions": "replacement must not be persisted"}
    missing = routed(sweep_scope, "put", f"{TEMPLATES}{missing_id}/update/", body)
    denied = routed(sweep_scope, "put", f"{TEMPLATES}{template.pk}/update/", body)
    assert_missing_parity(denied, missing, template.pk, missing_id)
    original = template.criteria
    template.refresh_from_db()
    assert template.criteria == original
    assert template.model == DIRECT
    assert template.config["jev_mapping"] == MAPPING


@pytest.mark.parametrize("boundary", ["workspace", "organization"])
def test_foreign_decision_execution_is_refused_before_dispatch(
    sweep_scope, eval_factory, boundary
):
    template = decision_template(eval_factory, boundary)
    missing_id = uuid4()
    with patch("model_hub.views.separate_evals.run_eval_func", autospec=True) as run:
        responses = [
            routed(
                sweep_scope,
                "post",
                "/model-hub/eval-playground/",
                {"template_id": str(pk), "model": None, "mapping": {"input": "yes"}},
            )
            for pk in (missing_id, template.pk)
        ]
    run.assert_not_called()
    assert_missing_parity(
        responses[1], responses[0], template.pk, missing_id, statuses=(400,)
    )


@pytest.mark.parametrize("model", [DIRECT, ROUTER], ids=["direct", "router"])
def test_owned_decision_dispatch_preserves_route_and_scope(
    sweep_scope, eval_factory, model
):
    template = decision_template(eval_factory, model=model)
    result = {"output": "Passed", "metadata": {"requested_model": model}}
    with patch(
        "model_hub.views.separate_evals.run_eval_func",
        autospec=True,
        return_value=result,
    ) as run:
        response = routed(
            sweep_scope,
            "post",
            "/model-hub/eval-playground/",
            {
                "template_id": str(template.pk),
                "model": model,
                "mapping": {"input": "yes"},
            },
        )
    assert response.status_code == 200, response.data
    assert response.data["result"] == result
    run.assert_called_once()
    args, kwargs = run.call_args
    assert args[1] == {"input": "yes"}
    assert args[2].pk == template.pk
    assert args[2].config["jev_mapping"] == MAPPING
    assert args[3].pk == sweep_scope.organization.pk
    assert kwargs["model"] == model
    assert kwargs["workspace"].pk == sweep_scope.workspace.pk


@pytest.mark.parametrize("model", [DIRECT, ROUTER], ids=["direct", "router"])
def test_saved_decision_version_preserves_route_mapping_and_scope(
    sweep_scope, eval_factory, model
):
    template = decision_template(eval_factory, model=model)
    response = routed(
        sweep_scope, "post", f"{TEMPLATES}{template.pk}/versions/create/", {}
    )
    assert response.status_code == 200, response.data
    version = EvalTemplateVersion.no_workspace_objects.get(
        pk=response.data["result"]["id"]
    )
    assert version.model == model
    assert version.config_snapshot["model"] == model
    assert version.config_snapshot["jev_mapping"] == SAVED_MAPPING
    assert version.organization_id == sweep_scope.organization.pk
    assert version.workspace_id == sweep_scope.workspace.pk
    assert version.version_number == 1
    assert version.is_default is True
    template.refresh_from_db()
    assert template.config["jev_mapping"] == MAPPING
    detail = routed(sweep_scope, "get", f"{TEMPLATES}{template.pk}/detail/")
    assert detail.status_code == 200, detail.data
    assert detail.data["result"]["model"] == model
    assert detail.data["result"]["config"]["jev_mapping"] == MAPPING
