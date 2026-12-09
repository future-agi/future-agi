"""Media offload: private storage, browser-reachable signing, opt-in, MIME
allowlist, size and count caps, PII projects, dedupe and cleanup."""

import base64
import json
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from tracer.models.observe_media import ObserveMedia
from tracer.models.project import Project
from tracer.utils import media_offload
from tracer.utils.media_offload import (
    DEFAULT_MIN_BYTES,
    offload_media,
    parse_media_ref,
    presign_media_url,
    put_media_object,
)

pytestmark = pytest.mark.django_db

PUT = "tracer.utils.media_offload.put_media_object"
OPT_IN = {"media_offload_enabled": True}
BIG = b"\x89PNG" + b"a" * (DEFAULT_MIN_BYTES + 100)


def _uri(payload=BIG, mime="image/png"):
    return f"data:{mime};base64,{base64.b64encode(payload).decode()}"


def _project(organization, workspace, name, metadata):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata=metadata,
    )


@pytest.fixture(autouse=True)
def fresh_policy_cache(monkeypatch):
    """Each test starts as a fresh process as far as bucket policy goes."""
    from tracer.services import export_destination

    monkeypatch.setattr(
        export_destination.StorageExportDestination,
        "_policy_enforced_buckets",
        set(),
        raising=False,
    )


@pytest.fixture
def on(organization, workspace):
    return _project(organization, workspace, "Opted in", OPT_IN)


# ---- opt in -------------------------------------------------------------


def test_offload_is_on_unless_the_project_opts_out(organization, workspace):
    # Offload is on by default now: a project without the key offloads.
    project = _project(organization, workspace, "Default", {})
    value = {"input": _uri()}
    with patch(PUT) as put:
        out = offload_media(value, project)
    put.assert_called_once()
    assert parse_media_ref(out["input"]) is not None
    assert ObserveMedia.no_workspace_objects.count() == 1


def test_a_false_flag_offloads_nothing(organization, workspace):
    project = _project(organization, workspace, "Off", {"media_offload_enabled": False})
    with patch(PUT) as put:
        assert offload_media(_uri(), project) == _uri()
    put.assert_not_called()


def test_module_documents_the_unconverted_consumers_and_the_collector_path():
    doc = media_offload.__doc__
    assert "media_offload_enabled" in doc
    assert "collector" in doc.lower()
    for consumer in ("eval", "dataset", "export", "public query"):
        assert consumer in doc.lower()


# ---- private storage -----------------------------------------------------


def _fake_client():
    client = Mock()
    client.bucket_exists.return_value = False
    return client


def test_media_goes_to_a_private_bucket_with_a_signed_read_only_policy(settings):
    settings.STORAGE_BACKEND = "minio"
    settings.UPLOAD_BUCKET_NAME = "content"
    client = _fake_client()
    with (
        patch("tfc.utils.storage_client.get_storage_client", return_value=client),
        patch("tfc.utils.storage_client.ensure_bucket") as public_bucket,
    ):
        put_media_object("observe-media/org/proj/abc.png", BIG, "image/png")
    # The anonymously readable content bucket is never used or created.
    public_bucket.assert_not_called()
    client.make_bucket.assert_called_once_with("content-private-media")
    statement = json.loads(client.set_bucket_policy.call_args.args[1])["Statement"][0]
    assert statement["Effect"] == "Deny"
    assert statement["Principal"] == "*"
    assert statement["Action"] == ["s3:GetObject"]
    assert statement["Resource"] == ["arn:aws:s3:::content-private-media/*"]
    assert statement["Condition"] == {
        "StringNotEquals": {"s3:signatureversion": "AWS4-HMAC-SHA256"}
    }
    kwargs = client.put_object.call_args.kwargs
    assert kwargs["bucket_name"] == "content-private-media"
    assert kwargs["object_name"] == "observe-media/org/proj/abc.png"
    assert kwargs["content_type"] == "image/png"
    names = [call[0] for call in client.mock_calls]
    assert names.index("set_bucket_policy") < names.index("put_object")


def test_media_is_not_stored_when_privacy_cannot_be_enforced(settings):
    settings.STORAGE_BACKEND = "minio"
    client = _fake_client()
    client.set_bucket_policy.side_effect = RuntimeError("policy unavailable")
    with patch("tfc.utils.storage_client.get_storage_client", return_value=client):
        with pytest.raises(ValueError):
            put_media_object("observe-media/o/p/a.png", BIG, "image/png")
    client.put_object.assert_not_called()


def test_only_observe_media_keys_use_the_private_media_bucket(settings):
    settings.STORAGE_BACKEND = "minio"
    with patch(
        "tfc.utils.storage_client.get_storage_client", return_value=_fake_client()
    ):
        with pytest.raises(ValueError):
            put_media_object("somewhere-else/a.png", BIG, "image/png")


# ---- browser-reachable signing -------------------------------------------


@pytest.mark.parametrize(
    "endpoint,authority",
    [
        ("http://localhost:9005", "localhost:9005"),
        ("https://media.example.test", "media.example.test"),
    ],
)
def test_signed_url_host_is_the_browser_facing_minio_url(
    settings, monkeypatch, endpoint, authority
):
    settings.STORAGE_BACKEND = "minio"
    settings.MINIO_URL = endpoint
    settings.UPLOAD_BUCKET_NAME = "content"
    monkeypatch.setenv("S3_ACCESS_KEY", "test-key")
    monkeypatch.setenv("S3_SECRET_KEY", "test-secret")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    url = presign_media_url("observe-media/o/p/a.png", 120)
    parsed = urlparse(url)
    assert parsed.netloc == authority
    assert parsed.path.startswith("/content-private-media/observe-media/o/p/a.png")
    assert parse_qs(parsed.query)["X-Amz-Expires"] == ["120"]


def _signed(settings, monkeypatch, key):
    settings.STORAGE_BACKEND = "minio"
    settings.MINIO_URL = "http://localhost:9005"
    monkeypatch.setenv("S3_ACCESS_KEY", "test-key")
    monkeypatch.setenv("S3_SECRET_KEY", "test-secret")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    return parse_qs(urlparse(presign_media_url(key, 60)).query)


def test_non_image_media_is_signed_as_an_attachment(settings, monkeypatch):
    query = _signed(settings, monkeypatch, "observe-media/o/p/a.wav")
    assert query["response-content-disposition"] == ["attachment"]


def test_image_media_is_signed_inline(settings, monkeypatch):
    query = _signed(settings, monkeypatch, "observe-media/o/p/a.png")
    assert "response-content-disposition" not in query


def test_non_image_upload_is_stored_as_an_attachment(settings):
    settings.STORAGE_BACKEND = "minio"
    client = _fake_client()
    with patch("tfc.utils.storage_client.get_storage_client", return_value=client):
        put_media_object("observe-media/o/p/a.wav", b"RIFF" * 2000, "audio/wav")
    metadata = client.put_object.call_args.kwargs["metadata"]
    assert metadata["Content-Disposition"] == "attachment"


# ---- MIME allowlist -------------------------------------------------------


@pytest.mark.parametrize(
    "mime",
    [
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "audio/wav",
        "audio/mpeg",
        "audio/ogg",
        "video/mp4",
        "video/webm",
    ],
)
def test_allowlisted_types_are_offloaded(on, mime):
    with patch(PUT):
        out = offload_media(_uri(mime=mime), on)
    assert parse_media_ref(out)["mime_type"] == mime


@pytest.mark.parametrize(
    "mime",
    [
        "image/svg+xml",
        "text/html",
        "image/svg",
        "application/xhtml+xml",
        "image/x-icon",
        "video/x-matroska",
    ],
)
def test_other_types_stay_inline(on, mime):
    value = _uri(mime=mime)
    with patch(PUT) as put:
        assert offload_media(value, on) == value
    put.assert_not_called()
    assert ObserveMedia.no_workspace_objects.count() == 0


# ---- caps ------------------------------------------------------------------


def test_oversize_media_is_left_inline_without_decoding(on, monkeypatch):
    monkeypatch.setattr(media_offload, "MAX_MEDIA_BYTES", 5000, raising=False)
    value = _uri(b"\x89PNG" + b"a" * 9000)
    with (
        patch(PUT) as put,
        patch("tracer.utils.media_offload.base64.b64decode") as decode,
    ):
        assert offload_media(value, on) == value
    decode.assert_not_called()
    put.assert_not_called()


def test_media_at_the_cap_is_still_offloaded(on, monkeypatch):
    payload = b"\x89PNG" + b"a" * 5000
    monkeypatch.setattr(media_offload, "MAX_MEDIA_BYTES", len(payload), raising=False)
    with patch(PUT):
        assert parse_media_ref(offload_media(_uri(payload), on)) is not None


def test_the_default_cap_is_bounded():
    assert 0 < media_offload.MAX_MEDIA_BYTES <= 50 * 1024 * 1024
    assert 0 < media_offload.MAX_ITEMS_PER_SPAN <= 100


def test_items_beyond_the_per_span_cap_stay_inline(on, monkeypatch):
    monkeypatch.setattr(media_offload, "MAX_ITEMS_PER_SPAN", 2, raising=False)
    uris = [_uri(b"\x89PNG" + bytes([n]) * 5000) for n in range(4)]
    with patch(PUT) as put:
        out = offload_media({"parts": uris}, on)["parts"]
    assert [parse_media_ref(item) is not None for item in out] == [
        True,
        True,
        False,
        False,
    ]
    assert out[2:] == uris[2:]
    assert put.call_count == 2


def test_the_item_cap_counts_per_call_not_across_calls(on, monkeypatch):
    monkeypatch.setattr(media_offload, "MAX_ITEMS_PER_SPAN", 1, raising=False)
    with patch(PUT):
        first = offload_media(_uri(b"\x89PNG" + b"1" * 5000), on)
        second = offload_media(_uri(b"\x89PNG" + b"2" * 5000), on)
    assert parse_media_ref(first) and parse_media_ref(second)


# ---- PII -------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["mask_pii", "hide_io", "redact", None])
def test_pii_redaction_projects_offload_nothing(organization, workspace, mode):
    metadata = {**OPT_IN, "pii_redaction_enabled": True}
    if mode:
        metadata["pii_redaction_mode"] = mode
    project = _project(organization, workspace, f"PII {mode}", metadata)
    value = {"input": _uri()}
    with patch(PUT) as put:
        assert offload_media(value, project) == value
    put.assert_not_called()


def test_a_disabled_pii_setting_does_not_block_offload(organization, workspace):
    project = _project(
        organization,
        workspace,
        "PII off",
        {**OPT_IN, "pii_redaction_enabled": False, "pii_redaction_mode": "mask_pii"},
    )
    with patch(PUT):
        assert parse_media_ref(offload_media(_uri(), project)) is not None


# ---- dedupe, escapes, cleanup --------------------------------------------


def test_the_same_bytes_with_another_type_are_stored_separately(on):
    with patch(PUT) as put:
        wav = offload_media(_uri(mime="audio/wav"), on)
        png = offload_media(_uri(mime="image/png"), on)
        again = offload_media(_uri(mime="audio/wav"), on)
    assert parse_media_ref(wav)["mime_type"] == "audio/wav"
    assert parse_media_ref(png)["mime_type"] == "image/png"
    assert parse_media_ref(wav)["id"] != parse_media_ref(png)["id"]
    assert parse_media_ref(again)["id"] == parse_media_ref(wav)["id"]
    assert put.call_count == 2
    keys = set(ObserveMedia.no_workspace_objects.values_list("storage_key", flat=True))
    assert len(keys) == 2


def test_a_match_followed_by_a_backslash_is_not_offloaded(on):
    # An escaped slash ends the match early; the tail would be left dangling.
    payload = base64.b64encode(BIG).decode()
    cut = len(payload) - (len(payload) % 4)
    text = f'"data:image/png;base64,{payload[:cut]}\\/{payload[cut:]}"'
    with patch(PUT) as put:
        assert offload_media(text, on) == text
    put.assert_not_called()


def test_soft_deleting_media_deletes_the_stored_object(
    on, django_capture_on_commit_callbacks
):
    with patch(PUT):
        ref = parse_media_ref(offload_media(_uri(), on))
    media = ObserveMedia.no_workspace_objects.get(id=ref["id"])
    with patch("tracer.utils.media_offload.delete_media_object") as delete:
        with django_capture_on_commit_callbacks(execute=True):
            media.delete()
    delete.assert_called_once_with(media.storage_key)
    media.refresh_from_db()
    assert media.deleted is True


def test_a_failed_object_delete_does_not_block_the_soft_delete(
    on, django_capture_on_commit_callbacks
):
    with patch(PUT):
        ref = parse_media_ref(offload_media(_uri(), on))
    media = ObserveMedia.no_workspace_objects.get(id=ref["id"])
    with patch(
        "tracer.utils.media_offload.delete_media_object", side_effect=RuntimeError
    ):
        with django_capture_on_commit_callbacks(execute=True):
            media.delete()
    media.refresh_from_db()
    assert media.deleted is True


@pytest.fixture(autouse=True)
def object_storage_backend(settings):
    """Offload needs S3 or MinIO storage."""
    settings.STORAGE_BACKEND = "minio"
