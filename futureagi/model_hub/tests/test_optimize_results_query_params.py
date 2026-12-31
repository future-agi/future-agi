"""The result pages of the old optimize runs.

They read a model's logged events, a store that is retired. A run made before
stays readable: its prompts are shown and its rows are none. The run is still
found through the caller's own organization and workspace, whatever text its
stored version or environment holds.
"""

import uuid
from datetime import UTC, datetime

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.optimize_dataset import OptimizeDataset

QUOTED_VERSION = "v1' OR 1=1 OR ModelVersion = '"
ENVIRONMENTS = [
    OptimizeDataset.EnvTypes.TRAINING,
    "Training' OR '1'='1",
    "Staging",
    "",
    "5",
]
PAGED_KINDS = ["right-answers", "prompt-template-explore"]
TEMPLATE_KIND = "prompt-template-result"
PROMPTS = ["Optimized prompt A", "Optimized prompt B"]

pytestmark = pytest.mark.django_db


def _make_run(organization, workspace, *, environment="Training"):
    # Created through the ORM to mimic rows saved before request validation.
    model = AIModel.all_objects.create(
        user_model_id=f"optimize-results-params-{uuid.uuid4()}",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=organization,
        workspace=workspace,
    )
    return OptimizeDataset.no_workspace_objects.create(
        name="Optimize results params run",
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        status=OptimizeDataset.StatusType.COMPLETED,
        environment=environment,
        version=QUOTED_VERSION,
        start_date=datetime(2026, 3, 4, 12, 0, tzinfo=UTC),
        end_date=datetime(2026, 3, 18, 12, 0, tzinfo=UTC),
        organization=organization,
        workspace=workspace,
        model=model,
        optimized_k_prompts=PROMPTS,
    )


def _post(client, kind, run):
    payload = {} if kind == TEMPLATE_KIND else {"page": 1, "limit": 10}
    return client.post(
        f"/model-hub/optimize-dataset/{run.model_id}/{kind}/{run.id}/",
        payload,
        format="json",
    )


@pytest.mark.parametrize("kind", PAGED_KINDS)
@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_paged_views_answer_an_empty_page(
    auth_client, organization, workspace, kind, environment
):
    run = _make_run(organization, workspace, environment=environment)

    response = _post(auth_client, kind, run)

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["results"] == []
    assert body["count"] == 0
    assert body["total_pages"] == 0
    assert body["current_page"] == 1
    assert body["next"] is False
    assert body["previous"] is False


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_template_results_view_keeps_the_prompts_of_the_run(
    auth_client, organization, workspace, environment
):
    run = _make_run(organization, workspace, environment=environment)

    response = _post(auth_client, TEMPLATE_KIND, run)

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"k_prompts": PROMPTS, "results": []}


@pytest.mark.parametrize("kind", [*PAGED_KINDS, TEMPLATE_KIND])
@pytest.mark.parametrize("same_organization", [True, False])
def test_a_run_outside_the_callers_scope_is_not_found(
    auth_client, organization, user, kind, same_organization
):
    owner = (
        organization
        if same_organization
        else Organization.objects.create(name="Other optimize organization")
    )
    hidden_workspace = Workspace.no_workspace_objects.create(
        name="Hidden optimize workspace",
        organization=owner,
        is_active=True,
        created_by=user,
    )
    run = _make_run(owner, hidden_workspace)

    response = _post(auth_client, kind, run)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert PROMPTS[0] not in response.content.decode()
