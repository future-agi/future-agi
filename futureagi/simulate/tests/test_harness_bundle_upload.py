import io
import json
import tarfile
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
    result = service().store_uploaded_bundle(uuid4(), uuid4(), bundle_archive())
    assert result["digest"] == bundle.digest
    assert result["bundle_artifact_id"]
    assert any(key.startswith("harness-sealed/") for key in storage)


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
        org, workspace, archives.pack_archive(files)
    )
    stored = service().load_uploaded_bundle(
        org, workspace, result["bundle_artifact_id"]
    )
    assert archives.read_archive(stored) == authoring_files()


def test_other_workspace_cannot_reference_bundle(storage):
    org, workspace = uuid4(), uuid4()
    result = service().store_uploaded_bundle(org, workspace, bundle_archive())
    for other_org, other_workspace in [(org, uuid4()), (uuid4(), workspace)]:
        with pytest.raises(HostedHarnessError) as error:
            service().load_uploaded_bundle(
                other_org, other_workspace, result["bundle_artifact_id"]
            )
        assert error.value.status_code == 404


def test_upload_size_limit(settings):
    settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES = 1
    with pytest.raises(HostedHarnessError) as error:
        service().check_uploaded_bundle(bundle_archive())
    assert error.value.code == "bundle_too_large"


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
