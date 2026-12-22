"""Sandbox preflight and create accept uploaded credential-file references."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models import HarnessEnvironmentCredentials
from simulate.serializers.harness_job import (
    HarnessAgentSecretReferenceSerializer,
    SecretReferenceSerializer,
)
from simulate.services.harness_credentials import (
    credential_file_ref,
    store_credential_file,
)

CLIENT = "simulate.services.harness_sandbox.HarnessSandboxClient"
RUNNER_REF = {
    "manager": "runner-temp-file",
    "key": "runner-file-123",
    "version": "1",
    "purpose": "target_provider",
}


def _upload_sandbox_file(client: APIClient, raw: bytes = b'{"type":"service_account"}'):
    response = client.post(
        "/simulate/api/harness-jobs/secret-files/",
        {
            "file": SimpleUploadedFile(
                "google.json", raw, content_type="application/json"
            ),
            "environment_name": "GOOGLE_APPLICATION_CREDENTIALS",
        },
        format="multipart",
    )
    assert response.status_code == 201, response.content
    return response.json()["secret_ref"]


def _payload_with_ref(secret_ref: dict) -> dict:
    from simulate.tests.test_harness_provider import _v1_payload

    payload = _v1_payload()
    payload["agent"] = {
        **payload["agent"],
        "secret_refs": {
            **payload["agent"]["secret_refs"],
            "GOOGLE_APPLICATION_CREDENTIALS": secret_ref,
        },
    }
    return payload


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_preflight_accepts_and_materializes_uploaded_credential_file(
    user, workspace
):
    client = APIClient()
    client.force_authenticate(user=user)
    raw = b'{"type":"service_account","project_id":"demo"}'
    secret_ref = _upload_sandbox_file(client, raw)
    assert secret_ref["manager"] == "harness_environment_file"
    assert secret_ref["purpose"] == "target_provider"

    captured_upload: list[tuple[bytes, str]] = []

    def _fake_upload(uploaded, environment_name):
        captured_upload.append((uploaded.read(), environment_name))
        return {"secret_ref": RUNNER_REF}

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="a" * 40,
        ),
        patch(f"{CLIENT}.upload_secret_file", side_effect=_fake_upload),
        patch(
            f"{CLIENT}.preflight",
            return_value={"status": "ready", "checks": []},
        ) as preflight_mock,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/preflight/",
            _payload_with_ref(secret_ref),
            format="json",
        )

    assert response.status_code == 200, response.content
    assert captured_upload == [(raw, "GOOGLE_APPLICATION_CREDENTIALS")]
    sent_payload = preflight_mock.call_args.args[0]
    assert sent_payload["secret_refs"]["GOOGLE_APPLICATION_CREDENTIALS"] == RUNNER_REF


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
def test_sandbox_create_accepts_materializes_and_records_uploaded_credential_file(
    user, workspace
):
    client = APIClient()
    client.force_authenticate(user=user)
    raw = b'{"type":"service_account","project_id":"demo"}'
    secret_ref = _upload_sandbox_file(client, raw)

    captured_upload: list[tuple[bytes, str]] = []

    def _fake_upload(uploaded, environment_name):
        captured_upload.append((uploaded.read(), environment_name))
        return {"secret_ref": RUNNER_REF}

    with (
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="a" * 40,
        ),
        patch(f"{CLIENT}.upload_secret_file", side_effect=_fake_upload),
        patch(
            f"{CLIENT}.submit",
            return_value={
                "job": {"job_id": "job-cred-file"},
                "status": {"stage": "queued"},
            },
        ) as submit_mock,
    ):
        response = client.post(
            "/simulate/api/harness-jobs/",
            _payload_with_ref(secret_ref),
            format="json",
        )

    assert response.status_code == 202, response.content
    assert captured_upload == [(raw, "GOOGLE_APPLICATION_CREDENTIALS")]
    sent_payload = submit_mock.call_args.args[0]
    assert sent_payload["secret_refs"]["GOOGLE_APPLICATION_CREDENTIALS"] == RUNNER_REF

    record = HarnessEnvironmentCredentials.no_workspace_objects.get(
        harness_job_id="job-cred-file"
    )
    assert record.credential_file_ids == [secret_ref["key"]]


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="sandbox")
@pytest.mark.parametrize(
    "endpoint,client_method",
    [
        ("/simulate/api/harness-jobs/preflight/", "preflight"),
        ("/simulate/api/harness-jobs/", "submit"),
    ],
)
def test_sandbox_rejects_missing_or_other_org_credential_file_ref(
    user, workspace, endpoint, client_method
):
    client = APIClient()
    client.force_authenticate(user=user)

    other_org = Organization.objects.create(name="Other Org")
    other_ws = Workspace.objects.create(
        name="Other WS", organization=other_org, is_active=True, created_by=user
    )
    other_file = store_credential_file(
        SimpleUploadedFile("other.json", b"{}"),
        "GOOGLE_APPLICATION_CREDENTIALS",
        organization=other_org,
        workspace=other_ws,
    )
    sibling_ws = Workspace.objects.create(
        name="Sibling WS",
        organization=workspace.organization,
        is_active=True,
        created_by=user,
    )
    sibling_ws_file = store_credential_file(
        SimpleUploadedFile("sibling.json", b"{}"),
        "GOOGLE_APPLICATION_CREDENTIALS",
        organization=workspace.organization,
        workspace=sibling_ws,
    )

    missing_ref = {
        "manager": "harness_environment_file",
        "key": str(uuid.uuid4()),
        "version": "1",
        "purpose": "target_provider",
    }

    for bad_ref in (
        missing_ref,
        credential_file_ref(other_file),
        credential_file_ref(sibling_ws_file),
    ):
        with (
            patch(
                "simulate.services.agent_versions.branch_head_of",
                return_value="a" * 40,
            ),
            patch(f"{CLIENT}.{client_method}") as runner_mock,
        ):
            response = client.post(endpoint, _payload_with_ref(bad_ref), format="json")

        assert response.status_code == 400, response.content
        runner_mock.assert_not_called()


def test_secret_reference_serializer_rejects_non_uuid_uploaded_file_key():
    serializer = HarnessAgentSecretReferenceSerializer(
        data={
            "manager": "harness_environment_file",
            "key": "not-a-uuid",
            "version": "1",
            "purpose": "target_provider",
        }
    )
    assert not serializer.is_valid()
    assert "key" in serializer.errors

    base_serializer = SecretReferenceSerializer(
        data={
            "manager": "harness_environment_file",
            "key": str(uuid.uuid4()),
            "version": "1",
            "purpose": "target_provider",
        }
    )
    assert not base_serializer.is_valid()
    assert "manager" in base_serializer.errors


@pytest.mark.django_db
@override_settings(HARNESS_PROVIDER="hosted")
def test_hosted_mode_still_rejects_sandbox_credential_file_ref(user, workspace):
    client = APIClient()
    client.force_authenticate(user=user)
    sandbox_ref = {
        "manager": "harness_environment_file",
        "key": str(uuid.uuid4()),
        "version": "1",
        "purpose": "target_provider",
    }

    with patch(
        "simulate.services.agent_versions.branch_head_of",
        return_value="a" * 40,
    ):
        preflight = client.post(
            "/simulate/api/harness-jobs/preflight/",
            _payload_with_ref(sandbox_ref),
            format="json",
        )
        create = client.post(
            "/simulate/api/harness-jobs/",
            _payload_with_ref(sandbox_ref),
            format="json",
            HTTP_IDEMPOTENCY_KEY="sandbox-file-ref-hosted",
        )

    assert preflight.status_code == 422, preflight.content
    assert create.status_code == 422, create.content
