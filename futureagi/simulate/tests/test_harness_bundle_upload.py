import io
import json
import tarfile
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.bundle_v2_helpers import (
    authoring_files,
    bundle_archive,
    bundle_files,
    canonical,
)


def service():
    from simulate.services import harness_bundle_upload

    return harness_bundle_upload


@pytest.fixture
def storage(monkeypatch):
    objects = {}
    monkeypatch.setattr(
        archives, "put_archive", lambda key, body: objects.__setitem__(key, body)
    )
    monkeypatch.setattr(archives, "get_archive", lambda key: objects[key])
    return objects


def test_valid_v2_bundle_is_stored_and_digest_returned(storage):
    bundle = service().check_uploaded_bundle(bundle_archive())
    assert bundle.source_digest == "a" * 64
    assert bundle.generator_version == "1"
    assert bundle.files == 1
    result = service().store_uploaded_bundle(
        organization_id=uuid4(), workspace_id=uuid4(), archive=bundle_archive()
    )
    assert result.digest == bundle.digest
    assert result.bundle_artifact_id
    assert any(key.startswith("harness-sealed/") for key in storage)


def test_stored_bundle_serializes_the_declared_response(storage):
    from simulate.serializers.harness_job import HarnessBundleUploadResponseSerializer

    result = service().store_uploaded_bundle(
        organization_id=uuid4(), workspace_id=None, archive=bundle_archive()
    )
    response = HarnessBundleUploadResponseSerializer(result).data
    assert response == {
        "bundle_artifact_id": result.bundle_artifact_id,
        "digest": result.digest,
        "source_digest": "a" * 64,
        "generator_version": "1",
    }
    parsed = HarnessBundleUploadResponseSerializer(data=response)
    assert parsed.is_valid(), parsed.errors


def test_prepare_returns_typed_provenance_without_a_request_payload(storage, settings):
    settings.HARNESS_BUNDLE_GENERATOR_VERSIONS = ("1",)
    org = uuid4()
    uploaded = service().store_uploaded_bundle(
        organization_id=org, workspace_id=None, archive=bundle_archive()
    )
    bundle = service().prepare_bundle_job(
        organization_id=org,
        workspace_id=None,
        bundle_artifact_id=uploaded.bundle_artifact_id,
    )
    assert bundle.job_metadata() == {
        "provided_bundle": True,
        "bundle_digest": uploaded.digest,
        "bundle_source_digest": uploaded.source_digest,
        "generator_version": uploaded.generator_version,
    }


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("v1", "bundle_schema_unsupported"),
        ("tamper", "bundle_file_mismatch"),
        ("extra", "bundle_unlisted_file"),
        ("digest", "bundle_file_mismatch"),
    ],
)
def test_invalid_bundle_rejected(change, code):
    files = authoring_files()
    manifest = json.loads(files["environment-bundle/manifest.json"])
    if change == "v1":
        manifest["schema_version"] = "futureagi.environment-bundle.v1"
    elif change == "tamper":
        files["environment-bundle/README.txt"] = b"modified"
    elif change == "extra":
        files["environment-bundle/hidden.py"] = b"unlisted"
    else:
        manifest["digest"] = "invalid"
    files["environment-bundle/manifest.json"] = canonical(manifest)
    with pytest.raises(HostedHarnessError) as error:
        service().check_uploaded_bundle(archives.pack_archive(files))
    assert error.value.code == code


def test_symlink_rejected():
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        member = tarfile.TarInfo("escape")
        member.type = tarfile.SYMTYPE
        member.linkname = "/etc/passwd"
        tar.addfile(member)
    with pytest.raises(HostedHarnessError) as error:
        service().check_uploaded_bundle(output.getvalue())
    assert error.value.code == "bundle_unsafe_path"


def test_runtime_validation_json_is_stripped(storage):
    files = authoring_files()
    for path in [
        "runtime-validation.json",
        "environment-bundle/runtime-validation.json",
        "environment-bundle/nested/runtime-validation.json",
        "scenarios/runtime-validation.json",
    ]:
        files[path] = b'{"status":"CERTIFIED"}'
    org, workspace = uuid4(), uuid4()
    result = service().store_uploaded_bundle(
        organization_id=org,
        workspace_id=workspace,
        archive=archives.pack_archive(files),
    )
    stored = service().load_uploaded_bundle(org, workspace, result.bundle_artifact_id)
    assert archives.read_archive(stored) == authoring_files()


def test_other_workspace_cannot_reference_bundle(storage):
    org, workspace = uuid4(), uuid4()
    result = service().store_uploaded_bundle(
        organization_id=org, workspace_id=workspace, archive=bundle_archive()
    )
    for other_org, other_workspace in [(org, uuid4()), (uuid4(), workspace)]:
        with pytest.raises(HostedHarnessError) as error:
            service().load_uploaded_bundle(
                other_org, other_workspace, result.bundle_artifact_id
            )
        assert error.value.status_code == 404


def test_upload_size_limit(settings):
    settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES = 1
    with pytest.raises(HostedHarnessError) as error:
        service().check_uploaded_bundle(bundle_archive())
    assert error.value.code == "bundle_too_large"


@pytest.mark.parametrize("inflated_limit", [128, 10_000_000])
def test_bundle_inflated_limit_never_exceeds_upload_limit(settings, inflated_limit):
    settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES = 4096
    settings.HARNESS_BUNDLE_UPLOAD_MAX_INFLATED_BYTES = inflated_limit
    files = authoring_files()
    files["large.txt"] = b"x" * 4097
    body = archives.pack_archive(files)
    assert len(body) < 4096
    with pytest.raises(HostedHarnessError) as error:
        service().store_uploaded_bundle(
            organization_id=uuid4(), workspace_id=uuid4(), archive=body
        )
    assert (error.value.code, error.value.status_code) == ("bundle_too_large", 422)


def test_store_parses_archive_once(storage):
    with patch.object(archives, "read_archive", wraps=archives.read_archive) as read:
        service().store_uploaded_bundle(
            organization_id=uuid4(), workspace_id=uuid4(), archive=bundle_archive()
        )
    assert read.call_count == 1


@pytest.mark.parametrize("malformation", ["truncated_gzip", "surrogate", "deep_json"])
def test_malformed_upload_returns_bundle_error(storage, malformation):
    files = authoring_files()
    if malformation == "truncated_gzip":
        body = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff"
    else:
        if malformation == "surrogate":
            manifest = json.loads(files["environment-bundle/manifest.json"])
            manifest["name"] = "\ud800"
            files["environment-bundle/manifest.json"] = json.dumps(manifest).encode()
        else:
            files["environment-bundle/manifest.json"] = b"[" * 2000 + b"0" + b"]" * 2000
        body = archives.pack_archive(files)
    with pytest.raises(HostedHarnessError) as error:
        service().store_uploaded_bundle(
            organization_id=uuid4(), workspace_id=uuid4(), archive=body
        )
    assert error.value.status_code == 422
    assert error.value.code.startswith("bundle_")
    assert storage == {}


def test_uploaded_proofs_and_coverage_are_stripped(storage):
    files = authoring_files()
    for name in ("scenario-proofs.json", "proofs.json", "coverage.json"):
        files[name] = b'{"proved":true,"proved_at":"2099-01-01T00:00:00Z"}'
    org, workspace = uuid4(), uuid4()
    uploaded = service().store_uploaded_bundle(
        organization_id=org,
        workspace_id=workspace,
        archive=archives.pack_archive(files),
    )
    stored = service().load_uploaded_bundle(org, workspace, uploaded.bundle_artifact_id)
    assert archives.read_archive(stored) == authoring_files()


@pytest.mark.parametrize(
    "code", ["NoSuchKey", "AccessDenied", "InternalError", "NoSuchBucket"]
)
def test_storage_errors_only_missing_key_is_not_found(code):
    from minio.error import S3Error

    fault = S3Error(None, code, "storage failure", "key", "request", "host")
    with patch.object(archives, "get_archive", side_effect=fault):
        if code == "NoSuchKey":
            with pytest.raises(HostedHarnessError) as error:
                service().load_uploaded_bundle(uuid4(), uuid4(), uuid4())
            assert (error.value.code, error.value.status_code) == (
                "bundle_not_found",
                404,
            )
        else:
            with pytest.raises(S3Error) as error:
                service().load_uploaded_bundle(uuid4(), uuid4(), uuid4())
            assert error.value is fault


@pytest.mark.django_db
def test_bundle_upload_is_throttled(organization, workspace, storage):
    from django.core.cache import cache

    from accounts.tests.test_rbac_regressions import _member_client
    from simulate.throttles import HarnessBundleUploadThrottle

    client = _member_client(organization, workspace)
    cache.clear()
    try:
        with patch.object(HarnessBundleUploadThrottle, "rate", "1/min"):
            first = client.post(
                "/simulate/api/harness-jobs/bundles/",
                {"file": SimpleUploadedFile("bundle.tgz", bundle_archive())},
                format="multipart",
            )
            second = client.post(
                "/simulate/api/harness-jobs/bundles/",
                {"file": SimpleUploadedFile("bundle.tgz", bundle_archive())},
                format="multipart",
            )
        assert first.status_code == 201
        assert second.status_code == 429
        assert "Retry-After" in second
    finally:
        cache.clear()


@pytest.mark.django_db
def test_viewer_cannot_upload(organization, workspace):
    from accounts.tests.test_rbac_regressions import _viewer_client

    result = _viewer_client(organization, workspace).post(
        "/simulate/api/harness-jobs/bundles/",
        {"file": SimpleUploadedFile("bundle.tgz", bundle_archive())},
        format="multipart",
    )
    assert result.status_code == 403


@pytest.mark.django_db
def test_bundle_upload_endpoint(organization, workspace, storage):
    from accounts.tests.test_rbac_regressions import _member_client

    result = _member_client(organization, workspace).post(
        "/simulate/api/harness-jobs/bundles/",
        {"file": SimpleUploadedFile("bundle.tgz", bundle_archive())},
        format="multipart",
    )
    assert result.status_code == 201
    assert (
        result.json()["digest"]
        == service().check_uploaded_bundle(bundle_archive()).digest
    )


@pytest.mark.django_db
def test_empty_credential_file_matches_response_contract(
    organization, workspace, settings
):
    from accounts.tests.test_rbac_regressions import _member_client
    from simulate.serializers.harness_job import (
        HarnessSecretFileUploadResponseSerializer,
    )

    settings.HARNESS_PROVIDER = "hosted"
    response = _member_client(organization, workspace).post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "file": SimpleUploadedFile("empty-token", b""),
            "environment_name": "TOKEN_FILE",
        },
        format="multipart",
    )
    assert response.status_code == 201
    assert response.json()["size"] == 0
    serializer = HarnessSecretFileUploadResponseSerializer(data=response.json())
    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
def test_invalid_credential_file_name_has_string_detail(organization, workspace):
    from accounts.tests.test_rbac_regressions import _member_client

    response = _member_client(organization, workspace).post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "file": SimpleUploadedFile("token", b"fixture"),
            "environment_name": "SIMULATOR_TOKEN",
        },
        format="multipart",
    )
    assert response.status_code == 400
    assert isinstance(response.json()["detail"], str)


def test_version_provenance_has_explicit_choices():
    from simulate.serializers.harness_environment import HarnessVersionSerializer

    assert set(HarnessVersionSerializer().fields["source_kind"].choices) == {
        "bundle",
        "platform",
    }


@pytest.mark.parametrize("path", ["contract.json", "environment-bundle/manifest.json"])
def test_authoring_required_files(path):
    files = authoring_files()
    del files[path]
    with pytest.raises(HostedHarnessError):
        service().check_uploaded_bundle(archives.pack_archive(files))


def test_bare_bundle_rejected():
    with pytest.raises(HostedHarnessError):
        service().check_uploaded_bundle(archives.pack_archive(bundle_files()))


@pytest.mark.parametrize(
    "path",
    ["runs/result.json", "generic-harness/internal.json", "runs/", "generic-harness/"],
)
def test_authoring_rejects_runtime_directories(path):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        for name, data in authoring_files().items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        member = tarfile.TarInfo(path)
        if path.endswith("/"):
            member.type = tarfile.DIRTYPE
        tar.addfile(member)
    with pytest.raises(HostedHarnessError) as error:
        service().check_uploaded_bundle(output.getvalue())
    assert error.value.code == "bundle_unexpected_path"


@pytest.mark.parametrize(
    "path", ["../escape", "environment-bundle/../escape", "/absolute"]
)
def test_unsafe_authoring_path(path):
    files = authoring_files()
    files[path] = b"unsafe"
    with pytest.raises(HostedHarnessError) as error:
        service().check_uploaded_bundle(archives.pack_archive(files))
    assert error.value.code == "bundle_unsafe_path"
