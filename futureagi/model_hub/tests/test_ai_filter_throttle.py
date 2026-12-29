"""The smart filter's platform budgets, enforced on POST /model-hub/ai-filter/."""

from collections.abc import Iterator
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.tests.annotation_queue_auth import create_workspace_member
from model_hub.tests.test_ai_filter_request_deadline import _completion
from model_hub.throttles import _wait_in_words
from tfc.utils.error_codes import get_error_message

URL = "/model-hub/ai-filter/"
BODY = {
    "mode": "build_filters",
    "query": "show failed calls",
    "schema": [
        {
            "field": "status",
            "label": "Status",
            "type": "enum",
            "category": "system",
            "operators": ["is", "is_not"],
            "choices": ["failed", "completed"],
        }
    ],
}


def _client(user, workspace) -> WorkspaceAwareAPIClient:
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _assert_refused(response, message_key: str) -> None:
    assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert response.data["code"] == "throttled"
    retry_after = int(response["Retry-After"])
    assert retry_after >= 1
    assert response.data["message"] == get_error_message(message_key).format(
        wait=_wait_in_words(retry_after)
    )


@pytest.fixture(autouse=True)
def _fresh_rate_windows() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def llm() -> Iterator[mock.MagicMock]:
    with mock.patch("agentic_eval.core.llm.llm.LLM") as llm_cls:
        llm_cls.return_value._get_completion_with_tools.return_value = _completion(
            '[{"field":"status","operator":"is","value":"failed"}]'
        )
        yield llm_cls.return_value


@pytest.mark.django_db
def test_user_budget_refuses_before_the_model_runs(user, workspace, llm):
    client = _client(user, workspace)
    with override_settings(
        SMART_FILTER_USER_THROTTLE_RATE="1/min",
        SMART_FILTER_ORG_THROTTLE_RATE="100/min",
    ):
        first = client.post(URL, BODY, format="json")
        second = client.post(URL, BODY, format="json")

    assert first.status_code == status.HTTP_200_OK
    _assert_refused(second, "SMART_FILTER_USER_THROTTLED")
    assert llm._get_completion_with_tools.call_count == 1


@pytest.mark.django_db
def test_organization_budget_is_shared_within_and_separate_across_organizations(
    user, organization, workspace, llm
):
    peer = create_workspace_member(
        organization, workspace, email_prefix="ai-filter-peer"
    )
    other_organization = Organization.objects.create(name="Other Organization")
    other_workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=other_organization,
        is_default=True,
        is_active=True,
    )
    outsider = create_workspace_member(
        other_organization, other_workspace, email_prefix="ai-filter-outsider"
    )

    with override_settings(
        SMART_FILTER_ORG_THROTTLE_RATE="1/min",
        SMART_FILTER_USER_THROTTLE_RATE="100/min",
    ):
        first = _client(user, workspace).post(URL, BODY, format="json")
        refused = _client(peer, workspace).post(URL, BODY, format="json")
        elsewhere = _client(outsider, other_workspace).post(URL, BODY, format="json")

    assert first.status_code == status.HTTP_200_OK
    _assert_refused(refused, "SMART_FILTER_ORGANIZATION_THROTTLED")
    assert elsewhere.status_code == status.HTTP_200_OK
    assert llm._get_completion_with_tools.call_count == 2
