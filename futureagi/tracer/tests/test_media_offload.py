"""Base64 media offload at ingest, and the signed-URL read endpoint."""

import base64
import hashlib
import uuid
from unittest.mock import patch

import pytest

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.utils.media_offload import (
    DEFAULT_MIN_BYTES,
    media_url_ttl_seconds,
    offload_media,
    offload_span_media,
    parse_media_ref,
)

pytestmark = pytest.mark.django_db

PUT = "tracer.utils.media_offload.put_media_object"
# Offload is off unless the project opts in.
OPT_IN = {"media_offload_enabled": True}


def _data_uri(payload: bytes, mime="image/png"):
    return f"data:{mime};base64,{base64.b64encode(payload).decode()}"


BIG = b"\x89PNG" + b"a" * (DEFAULT_MIN_BYTES + 100)
SMALL = b"\x89PNG" + b"a" * 100


def _project(organization, workspace, name="Media Project", metadata=None):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata=OPT_IN if metadata is None else metadata,
    )


@pytest.fixture
def media_project(organization, workspace):
    return _project(organization, workspace)


@pytest.fixture
def hidden_project(organization, workspace):
    return _project(
        organization,
        workspace,
        name="Hidden IO",
        metadata={
            **OPT_IN,
            "pii_redaction_enabled": True,
            "pii_redaction_mode": "hide_io",
        },
    )


def test_threshold_is_four_kib():
    assert DEFAULT_MIN_BYTES == 4096


def test_small_data_uri_stays_inline(media_project):
    value = {"messages": [{"image_url": {"url": _data_uri(SMALL)}}]}
    with patch(PUT) as put:
        assert offload_media(value, media_project) == value
    put.assert_not_called()
    assert ObserveMedia.no_workspace_objects.count() == 0


def test_large_data_uri_is_replaced_by_reference(media_project):
    uri = _data_uri(BIG)
    with patch(PUT) as put:
        out = offload_media(
            {"messages": [{"content": [{"image_url": {"url": uri}}]}]}, media_project
        )
    token = out["messages"][0]["content"][0]["image_url"]["url"]
    ref = parse_media_ref(token)
    assert ref["mime_type"] == "image/png"
    assert ref["size_bytes"] == len(BIG)
    media = ObserveMedia.no_workspace_objects.get(id=ref["id"])
    sha = hashlib.sha256(BIG).hexdigest()
    assert media.sha256 == sha
    assert media.project_id == media_project.id
    put.assert_called_once()
    args, kwargs = put.call_args
    assert (
        media.storage_key
        == f"observe-media/{media_project.organization_id}/{media_project.id}/{sha}.png"
    )
    assert BIG in args or BIG in kwargs.values()
    assert uri not in repr(out)


def test_same_bytes_dedupe_by_sha256(media_project):
    uri = _data_uri(BIG)
    with patch(PUT) as put:
        out = offload_media([uri, {"again": uri}], media_project)
    assert parse_media_ref(out[0])["id"] == parse_media_ref(out[1]["again"])["id"]
    assert ObserveMedia.no_workspace_objects.count() == 1
    assert put.call_count == 1
    with patch(PUT) as put:
        offload_media(uri, media_project)
    put.assert_not_called()


def test_same_bytes_in_two_projects_are_separate(
    organization, workspace, media_project
):
    other = _project(organization, workspace, name="Second")
    uri = _data_uri(BIG)
    with patch(PUT):
        a = offload_media(uri, media_project)
        b = offload_media(uri, other)
    assert parse_media_ref(a)["id"] != parse_media_ref(b)["id"]


def test_embedded_data_uri_in_text_is_replaced_in_place(media_project):
    with patch(PUT):
        out = offload_media(
            f"see ![x]({_data_uri(BIG, 'audio/wav')}) ok", media_project
        )
    assert out.startswith("see ![x](@@@fi-media:") and out.endswith("@@@) ok")


@pytest.mark.parametrize(
    "value",
    [
        "data:image/png;base64,!!!not-base64!!!" + "A" * 6000,
        "data:text/html;base64," + base64.b64encode(b"<b>" * 3000).decode(),
        "plain string " * 1000,
        12345,
        None,
    ],
)
def test_non_media_and_invalid_values_are_untouched(media_project, value):
    with patch(PUT) as put:
        assert offload_media(value, media_project) == value
    put.assert_not_called()


def test_hide_io_project_offloads_nothing(hidden_project):
    value = {"input": _data_uri(BIG)}
    with patch(PUT) as put:
        assert offload_media(value, hidden_project) == value
    put.assert_not_called()
    assert ObserveMedia.no_workspace_objects.count() == 0


def test_span_attributes_are_offloaded(media_project):
    attrs = {"input.value": _data_uri(BIG), "llm.model_name": "m", "n": 3}
    with patch(PUT):
        out = offload_span_media(attrs, media_project)
    assert parse_media_ref(out["input.value"]) is not None
    assert out["llm.model_name"] == "m" and out["n"] == 3


def test_upload_failure_keeps_value_inline(media_project):
    uri = _data_uri(BIG)
    with patch(PUT, side_effect=RuntimeError("storage down")):
        assert offload_media(uri, media_project) == uri
    assert ObserveMedia.no_workspace_objects.count() == 0


def test_signed_url_ttl_config(monkeypatch):
    monkeypatch.delenv("OBSERVE_MEDIA_URL_TTL_SECONDS", raising=False)
    assert media_url_ttl_seconds() == 300
    monkeypatch.setenv("OBSERVE_MEDIA_URL_TTL_SECONDS", "60")
    assert media_url_ttl_seconds() == 60
    monkeypatch.setenv("OBSERVE_MEDIA_URL_TTL_SECONDS", "999999")
    assert media_url_ttl_seconds() == 3600
    monkeypatch.setenv("OBSERVE_MEDIA_URL_TTL_SECONDS", "abc")
    assert media_url_ttl_seconds() == 300


def _stored(project, payload=BIG, mime="image/png"):
    with patch(PUT):
        token = offload_media(_data_uri(payload, mime), project)
    return parse_media_ref(token)["id"]


def _url(media_id):
    return f"/tracer/observe-media/{media_id}/url/"


SIGN = "tracer.views.observe_media.presign_media_url"


def test_endpoint_returns_short_lived_signed_url(
    auth_client, media_project, monkeypatch
):
    monkeypatch.setenv("OBSERVE_MEDIA_URL_TTL_SECONDS", "120")
    media_id = _stored(media_project)
    with patch(SIGN, return_value="https://storage.example/signed") as sign:
        response = auth_client.get(_url(media_id))
    assert response.status_code == 200
    result = response.json()["result"]
    assert result == {
        "url": "https://storage.example/signed",
        "mime_type": "image/png",
        "size_bytes": len(BIG),
        "expires_in": 120,
    }
    assert sign.call_args.kwargs.get("expires_in", sign.call_args.args[-1]) == 120


def test_endpoint_is_scoped_to_the_callers_projects(auth_client, user):
    other_org = Organization.objects.create(name="Other Org")
    other_ws = Workspace.no_workspace_objects.create(
        name="Other WS",
        organization=other_org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    other_project = _project(other_org, other_ws, name="Foreign")
    media_id = _stored(other_project)
    with patch(SIGN) as sign:
        response = auth_client.get(_url(media_id))
    assert response.status_code == 404
    sign.assert_not_called()


def test_endpoint_unknown_and_deleted_media_are_404(auth_client, media_project):
    with patch(SIGN) as sign:
        assert auth_client.get(_url(uuid.uuid4())).status_code == 404
        media_id = _stored(media_project)
        ObserveMedia.no_workspace_objects.filter(id=media_id).update(deleted=True)
        assert auth_client.get(_url(media_id)).status_code == 404
    sign.assert_not_called()


def test_endpoint_refuses_when_project_hides_io(auth_client, media_project):
    media_id = _stored(media_project)
    media_project.metadata = {
        "pii_redaction_enabled": True,
        "pii_redaction_mode": "hide_io",
    }
    media_project.save()
    with patch(SIGN) as sign:
        assert auth_client.get(_url(media_id)).status_code == 404
    sign.assert_not_called()


def test_endpoint_requires_authentication(api_client):
    assert api_client.get(_url(uuid.uuid4())).status_code in (401, 403)


@pytest.fixture(autouse=True)
def object_storage_backend(settings):
    """Offload needs S3 or MinIO storage."""
    settings.STORAGE_BACKEND = "minio"
