import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.response import Response

from simulate.models import HostedHarnessJob
from simulate.services import harness_bundle_upload as bundles
from simulate.services.harness_versioning import archives
from simulate.tests.bundle_v2_helpers import authoring_files, bundle_archive
from simulate.tests.test_harness_provider import _v1_payload


@pytest.fixture
def storage(monkeypatch):
    objects = {}
    monkeypatch.setattr(
        archives, "put_archive", lambda key, body: objects.__setitem__(key, body)
    )
    monkeypatch.setattr(archives, "get_archive", lambda key: objects[key])
    return objects


@pytest.fixture
def submit(organization, workspace, settings, storage):
    from accounts.tests.test_rbac_regressions import _member_client

    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_VERSIONING_ENABLED = False
    settings.ALK_SANDBOX_VERSION = "unrelated-package-version"
    settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"
    uploaded = bundles.store_uploaded_bundle(
        organization_id=organization.id,
        workspace_id=workspace.id,
        archive=bundle_archive(generator_version="2"),
    )
    source = {
        "kind": "bundle",
        "bundle_artifact_id": uploaded.bundle_artifact_id,
        "archive_artifact_id": str(uuid4()),
    }

    def create():
        with (
            patch(
                "simulate.services.harness_provider._validate_required_credential_files",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_provider.HostedHarnessProvider._dispatch",
                side_effect=lambda request, job: Response(
                    {"id": str(job.id)}, status=202
                ),
            ),
        ):
            return _member_client(organization, workspace).post(
                "/simulate/api/harness-jobs/",
                _v1_payload(source=source),
                format="json",
                HTTP_IDEMPOTENCY_KEY=str(uuid4()),
            )

    return create, source, uploaded


@pytest.mark.django_db
def test_bundle_job_sets_provided_bundle_and_authoring_key(submit, storage):
    create, _, uploaded = submit
    response = create()
    assert response.status_code == 202, response.data
    job = HostedHarnessJob.no_workspace_objects.get(id=response.data["id"])
    metadata = job.payload["metadata"]
    assert metadata["provided_bundle"] is True
    # Launch reads an authoring archive only from the job's own storage path.
    assert archives.own_authoring_key(job) == metadata["authoring_object_key"]
    uploaded_body = bundles.load_uploaded_bundle(
        job.organization_id, job.workspace_id, uploaded.bundle_artifact_id
    )
    assert storage[metadata["authoring_object_key"]] == uploaded_body
    packed = archives.read_archive(storage[metadata["authoring_object_key"]])
    assert packed == authoring_files(generator_version="2")
    assert (
        json.loads(packed["environment-bundle/manifest.json"])["digest"]
        == uploaded.digest
    )


@pytest.mark.django_db
def test_bundle_job_records_digest_and_generator_version(submit):
    create, _, uploaded = submit
    response = create()
    assert response.status_code == 202, response.data
    job = HostedHarnessJob.no_workspace_objects.get(id=response.data["id"])
    assert job.bundle_digest == uploaded.digest
    assert job.payload["metadata"]["generator_version"] == "2"
    assert job.payload["metadata"]["bundle_source_digest"] == "a" * 64


@pytest.mark.django_db
def test_version_mismatch_requests_rebuild(submit, settings):
    settings.HARNESS_BUNDLE_GENERATOR_VERSIONS = ("unsupported",)
    response = submit[0]()
    assert response.status_code == 409
    assert response.data["error"] == "bundle_version_mismatch"
    assert response.data["expected"] == ["unsupported"]
    assert response.data["got"] == "2"
    assert not HostedHarnessJob.no_workspace_objects.exists()


def test_bundle_job_source_archive_is_the_uploaded_source():
    from simulate.services.hosted_harness_gateway import acquire_source_archive

    artifact_id = uuid4()
    with patch(
        "simulate.services.hosted_harness_gateway.load_source_archive",
        return_value=b"uploaded source",
    ) as load:
        body, commit = acquire_source_archive(
            uuid4(),
            uuid4(),
            {"kind": "bundle", "archive_artifact_id": artifact_id},
            label="test",
        )
    assert body == b"uploaded source"
    assert commit == ""
    assert load.call_args.args[1] == artifact_id


def test_bundle_source_identity_preserves_both_uploads():
    from simulate.services.harness_versioning.backfill import legacy_source

    source = {
        "kind": "bundle",
        "archive_artifact_id": str(uuid4()),
        "bundle_artifact_id": str(uuid4()),
    }
    kind, facts = legacy_source({"source": source})
    assert kind == "bundle"
    assert facts == {key: value for key, value in source.items() if key != "kind"}


def test_versioned_bundle_keeps_source_for_preflight_and_reading():
    from types import SimpleNamespace

    from simulate.services.agent_reading_sandbox import version_source
    from simulate.services.harness_agent_versions import _payload_source

    source = {"archive_artifact_id": str(uuid4()), "bundle_artifact_id": str(uuid4())}
    runtime = SimpleNamespace(source_kind="bundle", source=source, agent_payload={})
    assert _payload_source(runtime) == {"kind": "bundle", **source}
    assert version_source(runtime) == {"kind": "bundle", **source}


@pytest.mark.django_db
def test_bundle_accepts_any_configured_generator_version(submit, settings):
    settings.HARNESS_BUNDLE_GENERATOR_VERSIONS = ("1", "2")
    response = submit[0]()
    assert response.status_code == 202, response.data


@pytest.mark.django_db
def test_bundle_rejects_unconfigured_generator_versions(submit, settings):
    settings.HARNESS_BUNDLE_GENERATOR_VERSIONS = ()
    response = submit[0]()
    assert response.status_code == 503
    assert response.data["error"] == "bundle_version_unconfigured"
    assert not HostedHarnessJob.no_workspace_objects.exists()


@pytest.mark.django_db(transaction=True)
def test_bundle_storage_io_precedes_job_transaction(submit):
    from django.db import connection

    original = bundles.store_bundle_authoring

    def store(*args, **kwargs):
        assert not connection.in_atomic_block
        return original(*args, **kwargs)

    with patch.object(bundles, "store_bundle_authoring", side_effect=store) as stored:
        response = submit[0]()
    assert response.status_code == 202
    stored.assert_called_once()
