"""The collector's own secret opens the media route and nothing else."""

import base64
import uuid
from unittest.mock import patch

import pytest

from tracer.models.project import Project
from tracer.utils.media_offload import DEFAULT_MIN_BYTES

pytestmark = pytest.mark.django_db

PUT = "tracer.utils.media_offload.put_media_object"
MEDIA_PATH = "/tracer/internal/observe-media/"
OTHER_PATH = "/tracer/internal/error-feed-v2/grouping/feature-claims/"
COLLECTOR_SECRET = "collector-media-secret-value"
INTERNAL_SECRET = "fleet-wide-internal-secret-value"
BIG = b"\x89PNG" + b"a" * (DEFAULT_MIN_BYTES + 100)


@pytest.fixture
def secrets_set(settings, monkeypatch):
    settings.INTERNAL_API_SECRET = INTERNAL_SECRET
    monkeypatch.setenv("FI_COLLECTOR_MEDIA_SECRET", COLLECTOR_SECRET)


@pytest.fixture
def opted_in(organization, workspace):
    return Project.objects.create(
        name="Collector Secret",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={"media_offload_enabled": True},
    )


def _post_media(client, project_id, secret):
    body = {
        "project_id": str(project_id),
        "mime_type": "image/png",
        "data": base64.b64encode(BIG).decode(),
    }
    return client.post(
        MEDIA_PATH,
        body,
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {secret}",
    )


def test_the_collector_secret_stores_media(client, opted_in, secrets_set):
    with patch(PUT):
        response = _post_media(client, opted_in.id, COLLECTOR_SECRET)
    assert response.status_code == 200, response.content


def test_the_fleet_wide_internal_secret_is_refused_on_the_media_route(
    client, opted_in, secrets_set
):
    with patch(PUT) as put:
        response = _post_media(client, opted_in.id, INTERNAL_SECRET)
    assert response.status_code in (401, 403)
    put.assert_not_called()


def test_the_route_is_closed_when_no_collector_secret_is_configured(
    client, opted_in, settings, monkeypatch
):
    settings.INTERNAL_API_SECRET = INTERNAL_SECRET
    monkeypatch.delenv("FI_COLLECTOR_MEDIA_SECRET", raising=False)
    with patch(PUT) as put:
        for secret in ("", INTERNAL_SECRET):
            assert _post_media(client, opted_in.id, secret).status_code in (401, 403)
    put.assert_not_called()


def test_the_collector_secret_is_refused_on_every_other_internal_route(
    client, secrets_set
):
    response = client.post(
        OTHER_PATH,
        {},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {COLLECTOR_SECRET}",
    )
    assert response.status_code in (401, 403)


def test_an_unknown_project_is_not_found_with_the_collector_secret(client, secrets_set):
    response = _post_media(client, uuid.uuid4(), COLLECTOR_SECRET)
    assert response.status_code == 404
