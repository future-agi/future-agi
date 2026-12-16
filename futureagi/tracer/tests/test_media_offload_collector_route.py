"""The internal route the fi-collector (Go OTLP path) stores span media through.

It applies the same rules as ``offload_media`` (on unless the project sets
``media_offload_enabled`` false, no PII redaction, allowlisted type, min/max
size, valid base64) and returns the same row, and so the same reference token,
as the Django ingest path for the same bytes.
"""

import base64
import hashlib
import uuid
from unittest.mock import patch

import pytest

from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.utils import media_offload
from tracer.utils.media_offload import (
    DEFAULT_MIN_BYTES,
    make_media_ref,
    offload_media,
    parse_media_ref,
)

pytestmark = pytest.mark.django_db

PUT = "tracer.utils.media_offload.put_media_object"
PATH = "/tracer/internal/observe-media/"
SECRET = "test-collector-media-secret"
OPT_IN = {"media_offload_enabled": True}
BIG = b"\x89PNG" + b"a" * (DEFAULT_MIN_BYTES + 100)
SMALL = b"\x89PNG" + b"a" * 100


@pytest.fixture(autouse=True)
def _collector_secret(monkeypatch):
    monkeypatch.setenv("FI_COLLECTOR_MEDIA_SECRET", SECRET)


def _project(organization, workspace, name="Collector Media", metadata=None):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata=OPT_IN if metadata is None else metadata,
    )


@pytest.fixture
def on(organization, workspace):
    return _project(organization, workspace)


def _post(client, project_id, data=BIG, mime="image/png", secret=SECRET, raw=None):
    body = {
        "project_id": str(project_id),
        "mime_type": mime,
        "data": raw if raw is not None else base64.b64encode(data).decode(),
    }
    headers = {"HTTP_AUTHORIZATION": f"Bearer {secret}"} if secret else {}
    return client.post(PATH, body, content_type="application/json", **headers)


def test_route_stores_media_like_the_django_path(client, on):
    with patch(PUT) as put:
        response = _post(client, on.id)
    assert response.status_code == 200, response.content
    body = response.json()
    media = ObserveMedia.no_workspace_objects.get(id=body["id"])
    sha = hashlib.sha256(BIG).hexdigest()
    assert body == {
        "id": str(media.id),
        "mime_type": "image/png",
        "size_bytes": len(BIG),
        "token": make_media_ref(media),
    }
    assert media.project_id == on.id and media.sha256 == sha
    assert media.organization_id == on.organization_id
    assert media.workspace_id == on.workspace_id
    assert media.storage_key == (
        f"observe-media/{on.organization_id}/{on.id}/{sha}.png"
    )
    put.assert_called_once()


def test_route_and_django_ingest_give_the_same_token_for_the_same_bytes(client, on):
    uri = f"data:image/png;base64,{base64.b64encode(BIG).decode()}"
    with patch(PUT) as put:
        via_django = offload_media(uri, on)
        via_collector = _post(client, on.id).json()["token"]
        again = _post(client, on.id).json()["token"]
    assert via_collector == via_django == again
    assert parse_media_ref(via_collector)["size_bytes"] == len(BIG)
    assert ObserveMedia.no_workspace_objects.count() == 1
    assert put.call_count == 1


def test_the_same_bytes_with_another_type_get_another_row(client, on):
    with patch(PUT):
        png = _post(client, on.id).json()["id"]
        wav = _post(client, on.id, mime="audio/wav").json()["id"]
    assert png != wav


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"media_offload_enabled": "true"},
        {"pii_redaction_enabled": False},
    ],
)
def test_default_on_projects_store_media(client, organization, workspace, metadata):
    project = _project(organization, workspace, metadata=metadata)
    with patch(PUT) as put:
        response = _post(client, project.id)
    assert response.status_code == 200, response.content
    put.assert_called_once()
    media = ObserveMedia.no_workspace_objects.get(id=response.json()["id"])
    assert media.project_id == project.id


@pytest.mark.parametrize(
    "metadata",
    [
        {"media_offload_enabled": False},
        {**OPT_IN, "pii_redaction_enabled": True},
        {**OPT_IN, "pii_redaction_enabled": True, "pii_redaction_mode": "hide_io"},
        {**OPT_IN, "pii_redaction_enabled": True, "pii_redaction_mode": "mask_pii"},
    ],
)
def test_opted_out_and_pii_projects_store_nothing(
    client, organization, workspace, metadata
):
    project = _project(organization, workspace, metadata=metadata)
    with patch(PUT) as put:
        response = _post(client, project.id)
    assert response.status_code == 409
    put.assert_not_called()
    assert ObserveMedia.no_workspace_objects.count() == 0


def test_unknown_and_deleted_projects_are_404(client, on):
    with patch(PUT) as put:
        assert _post(client, uuid.uuid4()).status_code == 404
        on.deleted = True
        on.save()
        assert _post(client, on.id).status_code == 404
    put.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mime": "image/svg+xml"},
        {"mime": "text/html"},
        {"data": SMALL},
        {"raw": "!!!not-base64!!!" + "A" * 6000},
        {"raw": "QUFB" * 2000 + "A"},
    ],
)
def test_media_the_django_path_keeps_inline_is_refused(client, on, kwargs):
    with patch(PUT) as put:
        response = _post(client, on.id, **kwargs)
    assert response.status_code == 400
    put.assert_not_called()
    assert ObserveMedia.no_workspace_objects.count() == 0


def test_oversize_media_is_refused_without_decoding(client, on, monkeypatch):
    monkeypatch.setattr(media_offload, "MAX_MEDIA_BYTES", 5000, raising=False)
    with (
        patch(PUT) as put,
        patch("tracer.utils.media_offload.base64.b64decode") as decode,
    ):
        response = _post(client, on.id, data=b"\x89PNG" + b"a" * 9000)
    assert response.status_code == 400
    decode.assert_not_called()
    put.assert_not_called()


def test_a_storage_failure_is_a_retryable_error_without_details(client, on):
    with patch(PUT, side_effect=RuntimeError("s3://bucket/key?X-Amz-Signature=x")):
        response = _post(client, on.id)
    assert response.status_code == 503
    assert b"X-Amz" not in response.content and b"s3://" not in response.content
    assert ObserveMedia.no_workspace_objects.count() == 0


@pytest.mark.parametrize("secret", [None, "wrong-secret"])
def test_route_requires_the_internal_secret(client, on, secret):
    with patch(PUT) as put:
        response = _post(client, on.id, secret=secret)
    assert response.status_code in (401, 403)
    put.assert_not_called()


def test_route_is_closed_when_no_secret_is_configured(client, on, monkeypatch):
    monkeypatch.delenv("FI_COLLECTOR_MEDIA_SECRET", raising=False)
    with patch(PUT) as put:
        response = _post(client, on.id, secret="")
        response_with_header = client.post(
            PATH,
            {"project_id": str(on.id), "mime_type": "image/png", "data": "x"},
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer ",
        )
    assert response.status_code in (401, 403)
    assert response_with_header.status_code in (401, 403)
    put.assert_not_called()


def test_a_users_session_cannot_call_the_route(auth_client, on):
    with patch(PUT) as put:
        response = auth_client.post(
            PATH,
            {
                "project_id": str(on.id),
                "mime_type": "image/png",
                "data": base64.b64encode(BIG).decode(),
            },
            format="json",
        )
    assert response.status_code in (401, 403)
    put.assert_not_called()


def test_module_no_longer_documents_the_collector_gap():
    doc = media_offload.__doc__.lower()
    assert "without this offload" not in doc
    assert "internal/observe-media" in doc
