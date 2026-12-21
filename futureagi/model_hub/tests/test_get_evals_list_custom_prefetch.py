"""Regression tests for GetEvalsListView custom-eval prefetching and search."""

import uuid

import pytest
from django.urls import reverse
from rest_framework import status

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate
from model_hub.tests.test_eval_list_and_table_visibility import (
    _auth_client,
    _make_org_and_user,
)


@pytest.mark.django_db
class TestGetEvalsListCustomPrefetch:
    """Ensure get_evals_list succeeds when user-built templates match."""

    def test_get_evals_list_with_search_text_and_user_built_template(self):
        org, ws, user = _make_org_and_user("search-prefetch")
        dataset = Dataset.no_workspace_objects.create(
            name="Search Prefetch Dataset",
            organization=org,
            workspace=ws,
            user=user,
        )
        matching_name = f"sss_custom_eval_{uuid.uuid4().hex[:6]}"
        EvalTemplate.no_workspace_objects.create(
            name=matching_name,
            owner=OwnerChoices.USER.value,
            organization=org,
            workspace=ws,
            visible_ui=True,
            config={"output": "score", "required_keys": ["input"]},
            description="User template matching search_text",
        )
        EvalTemplate.no_workspace_objects.create(
            name=f"other_eval_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org,
            workspace=ws,
            visible_ui=True,
            config={"output": "score", "required_keys": ["input"]},
            description="Non-matching user template",
        )

        url = reverse("get-evals-list", kwargs={"dataset_id": dataset.id})
        with _auth_client(user, org, ws) as client:
            resp_search = client.get(url, {"search_text": "sss"})
            resp_user_built = client.get(
                url, {"eval_categories": "user_built", "search_text": "sss"}
            )
            resp_all = client.get(url)

        assert resp_search.status_code == status.HTTP_200_OK, resp_search.data
        assert resp_user_built.status_code == status.HTTP_200_OK, resp_user_built.data
        assert resp_all.status_code == status.HTTP_200_OK, resp_all.data

        search_names = {
            item["name"] for item in resp_search.data["result"]["evals"]
        }
        user_built_names = {
            item["name"] for item in resp_user_built.data["result"]["evals"]
        }
        all_names = {item["name"] for item in resp_all.data["result"]["evals"]}

        assert matching_name in search_names
        assert user_built_names == {matching_name}
        assert matching_name in all_names
