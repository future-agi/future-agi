"""Support sessions cannot change provider keys, custom models or review links."""

import hashlib
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models import OrgApiKey
from accounts.services.sos_service import start_sos_session
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueue, ReviewInvite
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice
from model_hub.models.develop_dataset import Dataset
from model_hub.models.metric import Metric
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

KEYS = "/model-hub/api-keys/"
CREATE_MODEL = "/model-hub/custom_models/create/"
EDIT_MODEL = "/model-hub/custom_models/edit/"
DELETE_MODEL = "/model-hub/custom_models/delete/"
SAVED_KEY = "synthetic-saved-key"
OTHER_KEY = "synthetic-other-key"


@pytest.fixture
def support(user, workspace):
    access = start_sos_session(user, source="provider-credentials")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def owner(user, workspace):
    return sign_in(user, workspace=workspace)


@pytest.fixture
def api_key(user, workspace):
    """The organization's own full key, as an integration sends it."""
    key = OrgApiKey.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.fixture
def provider_key(user, workspace):
    return ApiKey.no_workspace_objects.create(
        provider="openai",
        key=SAVED_KEY,
        organization=workspace.organization,
        workspace=workspace,
        user=user,
    )


@pytest.fixture
def custom_model(user, workspace):
    return CustomAIModel.no_workspace_objects.create(
        user_model_id="customer-model",
        provider="openai",
        input_token_cost=1,
        output_token_cost=2,
        organization=workspace.organization,
        workspace=workspace,
        user=user,
    )


@pytest.fixture
def metric(custom_model):
    ai_model = AIModel.objects.create(
        id=custom_model.id,
        user_model_id="metric-model",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        organization=custom_model.organization,
        workspace=custom_model.workspace,
    )
    return Metric.objects.create(
        name="Answer quality",
        text_prompt="Judge the answer",
        model=ai_model,
        metric_type=Metric.MetricTypes.WHOLE_USER_OUTPUT,
        used_in=Metric.UsedIn.MODEL,
        datasets=[],
    )


@pytest.fixture
def review_queue(workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Reviewed", organization=workspace.organization, workspace=workspace
    )
    return AnnotationQueue.no_workspace_objects.create(
        name="Result review",
        organization=workspace.organization,
        workspace=workspace,
        dataset=dataset,
        created_by=user,
        status="active",
        metadata={"mode": "rubric"},
    )


@pytest.fixture
def invite(review_queue):
    return ReviewInvite.objects.create(
        queue=review_queue,
        email="reviewer@example.com",
        token_hash=hashlib.sha256(b"synthetic").hexdigest(),
        item_ids=[],
        expires_at=timezone.now() + timedelta(days=1),
    )


def _rows(model):
    manager = getattr(model, "no_workspace_objects", model.objects)
    return list(manager.order_by("pk").values())


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


def test_support_session_cannot_write_provider_keys(support, provider_key):
    before = _rows(ApiKey)
    detail = f"{KEYS}{provider_key.id}/"
    body = {"provider": "openai", "key": OTHER_KEY}

    with patch(
        "model_hub.views.run_prompt.ApiKeyViewSet._refresh_model_discovery"
    ) as discovery:
        for response in (
            support.post(KEYS, body, format="json"),
            support.put(detail, body, format="json"),
            support.patch(detail, {"key": OTHER_KEY}, format="json"),
            support.post(f"{detail}refresh-models/"),
            support.delete(detail),
        ):
            _assert_refused(response)

    discovery.assert_not_called()
    assert _rows(ApiKey) == before


def test_support_session_reads_provider_keys_masked(support, provider_key):
    response = support.get(KEYS)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert "openai" in response.content.decode()
    assert SAVED_KEY not in response.content.decode()


def test_owner_still_replaces_a_provider_key(owner, provider_key):
    with patch("model_hub.views.run_prompt.ApiKeyViewSet._refresh_model_discovery"):
        response = owner.post(
            KEYS, {"provider": "openai", "key": OTHER_KEY}, format="json"
        )

    assert response.status_code < 300, response.content
    provider_key.refresh_from_db()
    assert provider_key.actual_key == OTHER_KEY


def test_support_session_cannot_write_custom_models(support, custom_model):
    before = _rows(CustomAIModel)

    with patch("model_hub.views.custom_model.validate_model_working") as validate:
        for response in (
            support.post(
                CREATE_MODEL,
                {
                    "model_provider": "openai",
                    "model_name": "gpt-4-turbo",
                    "input_token_cost": 0.01,
                    "output_token_cost": 0.03,
                    "config_json": {"key": OTHER_KEY},
                },
                format="json",
            ),
            support.patch(
                EDIT_MODEL,
                {"id": str(custom_model.id), "key": OTHER_KEY},
                format="json",
            ),
            support.post(
                f"/model-hub/custom-models/{custom_model.id}/",
                {"model_name": "renamed"},
                format="json",
            ),
            support.delete(
                DELETE_MODEL, {"ids": [str(custom_model.id)]}, format="json"
            ),
        ):
            _assert_refused(response)

    validate.assert_not_called()
    assert _rows(CustomAIModel) == before


def test_support_session_reads_custom_models(support, custom_model):
    for url, query in (
        ("/model-hub/custom-models/", {}),
        (f"/model-hub/custom-models/{custom_model.id}/", {}),
        (EDIT_MODEL, {"id": str(custom_model.id)}),
    ):
        response = support.get(url, query)
        assert response.status_code == status.HTTP_200_OK, (url, response.content)


def test_owner_still_deletes_a_custom_model(owner, custom_model):
    response = owner.delete(
        DELETE_MODEL, {"ids": [str(custom_model.id)]}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content


def test_support_session_cannot_write_review_links(support, review_queue, invite):
    before = _rows(ReviewInvite)
    invites = f"/model-hub/annotation-queues/{review_queue.id}/invites/"

    for response in (
        support.post(invites, {"emails": ["outside@example.com"]}, format="json"),
        support.patch(f"{invites}{invite.id}/", {}, format="json"),
        support.delete(f"{invites}{invite.id}/"),
        support.delete(f"{invites}{uuid.uuid4()}/"),
    ):
        _assert_refused(response)

    assert _rows(ReviewInvite) == before
    listed = support.get(invites)
    assert listed.status_code == status.HTTP_200_OK, listed.content


def test_owner_still_revokes_a_review_link(owner, review_queue, invite):
    response = owner.delete(
        f"/model-hub/annotation-queues/{review_queue.id}/invites/{invite.id}/"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    invite.refresh_from_db()
    assert invite.revoked_at is not None


def _model_setting_writes(client, custom_model, metric):
    """The default metric, the baseline and a new price, in that order."""
    base = "/model-hub/custom_models/"
    return (
        client.post(
            f"{base}update-metric/{custom_model.id}/",
            {"metric_id": str(metric.id)},
            format="json",
        ),
        client.post(
            f"{base}update-baseline/{custom_model.id}/",
            {"environment": "Production", "model_version": "v2"},
            format="json",
        ),
        client.post(
            f"{base}{custom_model.id}/prices/",
            {
                "effective_from": (timezone.now() + timedelta(days=1)).isoformat(),
                "input_token_cost": 9,
                "output_token_cost": 9,
            },
            format="json",
        ),
    )


def test_support_session_cannot_write_custom_model_settings(
    support, custom_model, metric
):
    before = (_rows(CustomAIModel), _rows(CustomAIModelPrice))

    for response in _model_setting_writes(support, custom_model, metric):
        _assert_refused(response)

    assert (_rows(CustomAIModel), _rows(CustomAIModelPrice)) == before
    prices = support.get(f"/model-hub/custom_models/{custom_model.id}/prices/")
    assert prices.status_code == status.HTTP_200_OK, prices.content


@pytest.mark.parametrize("caller", ["owner", "api_key"])
def test_customer_still_writes_custom_model_settings(
    request, custom_model, metric, caller
):
    client = request.getfixturevalue(caller)
    prices = custom_model.price_history.count()

    for response in _model_setting_writes(client, custom_model, metric):
        assert response.status_code == status.HTTP_200_OK, response.content

    custom_model.refresh_from_db()
    assert custom_model.default_metric_id == metric.id
    assert custom_model.baseline_model_version == "v2"
    assert custom_model.price_history.count() == prices + 1
