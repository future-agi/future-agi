"""A credential file staged in one workspace is usable only in that workspace."""

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from accounts.models.workspace import Workspace
from simulate.models import HostedHarnessSecret
from simulate.services.harness_agent_versions import staged_credential_files
from simulate.services.harness_credentials import (
    ANY_WORKSPACE,
    HOSTED_FILE_KEY_PREFIX,
    staged_file_in_workspace,
    staged_file_key,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import (
    TARGET_GOOGLE_ADC_ALIAS,
    resolve_secret_reference,
)

SECRET_FILES = "/simulate/api/harness-jobs/secret-files/"
DOCUMENT = {
    "type": "service_account",
    "project_id": "p",
    "client_email": "c@example.test",
    "private_key": "val-adc-staged",
}


@pytest.fixture
def other_workspace(user, organization):
    return Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _stage(organization, workspace):
    key = staged_file_key(workspace)
    HostedHarnessSecret.objects.create(
        organization=organization,
        name=key,
        version="1",
        encrypted_value=json.dumps(DOCUMENT),
    )
    return {
        "manager": "platform-vault",
        "key": key,
        "version": "1",
        "purpose": "target_provider",
    }


@pytest.mark.django_db
def test_staged_file_resolves_in_its_own_workspace(organization, workspace):
    ref = _stage(organization, workspace)

    value = resolve_secret_reference(
        organization, TARGET_GOOGLE_ADC_ALIAS, ref, workspace=workspace
    )

    assert json.loads(value)["private_key"] == "val-adc-staged"


@pytest.mark.django_db
@pytest.mark.parametrize("use_none", [False, True])
def test_staged_file_is_not_found_in_another_workspace(
    organization, workspace, other_workspace, use_none
):
    ref = _stage(organization, workspace)

    with pytest.raises(HostedHarnessError) as missing:
        resolve_secret_reference(
            organization,
            TARGET_GOOGLE_ADC_ALIAS,
            ref,
            workspace=None if use_none else other_workspace,
        )

    assert missing.value.code == "secret_not_found"
    assert missing.value.status_code == 422


@pytest.mark.django_db
def test_binding_a_file_staged_in_another_workspace_is_refused(
    organization, workspace, other_workspace
):
    ref = _stage(organization, workspace)

    with pytest.raises(HostedHarnessError) as missing:
        staged_credential_files(organization, [ref], workspace=other_workspace)
    assert missing.value.code == "secret_not_found"

    [same] = staged_credential_files(organization, [ref], workspace=workspace)
    assert b"val-adc-staged" in same.content


@pytest.mark.django_db
def test_files_without_a_workspace_in_their_key_resolve_as_before(
    organization, workspace, other_workspace
):
    ref = _stage(organization, None)
    assert ref["key"].startswith(HOSTED_FILE_KEY_PREFIX)

    for where in (workspace, other_workspace, None, ANY_WORKSPACE):
        assert staged_file_in_workspace(ref, where)


@pytest.mark.django_db
def test_upload_stages_the_file_in_the_request_workspace(
    auth_client, settings, workspace, other_workspace, monkeypatch
):
    monkeypatch.setattr(
        "simulate.views.harness_job.get_harness_provider",
        lambda: type("Hosted", (), {"name": "hosted"})(),
    )
    staged = auth_client.post(
        SECRET_FILES,
        {
            "file": SimpleUploadedFile(
                "adc.json", json.dumps(DOCUMENT).encode(), "application/json"
            ),
            "environment_name": "GOOGLE_APPLICATION_CREDENTIALS",
        },
        format="multipart",
    )

    assert staged.status_code == 201, staged.content
    ref = staged.json()["secret_ref"]
    assert staged_file_in_workspace(ref, workspace)
    assert not staged_file_in_workspace(ref, other_workspace)


def _adc_refs(ref):
    return {TARGET_GOOGLE_ADC_ALIAS: ref}


@pytest.mark.django_db
def test_the_legacy_reader_uses_the_environment_s_workspace(
    organization, workspace, other_workspace
):
    from types import SimpleNamespace

    from simulate.services.harness_agent_versions import _legacy_values

    ref = _stage(organization, workspace)

    def environment(where):
        return SimpleNamespace(
            payload={"agent": {"secret_refs": _adc_refs(ref)}}, workspace=where
        )

    secret_set, _ = _legacy_values(environment(workspace), organization)
    assert TARGET_GOOGLE_ADC_ALIAS in secret_set.files
    with pytest.raises(HostedHarnessError) as missing:
        _legacy_values(environment(other_workspace), organization)
    assert missing.value.code == "secret_not_found"


@pytest.mark.django_db
def test_creating_with_a_file_staged_elsewhere_is_secret_not_found(
    organization, workspace, other_workspace
):
    from simulate.services.harness_agent_versions import submitted_credentials

    ref = _stage(organization, workspace)

    with pytest.raises(HostedHarnessError) as refused:
        submitted_credentials(organization, _adc_refs(ref), {}, other_workspace)

    assert (refused.value.code, refused.value.status_code) == ("secret_not_found", 422)
    created = submitted_credentials(organization, _adc_refs(ref), {}, workspace)
    assert TARGET_GOOGLE_ADC_ALIAS in created.secret_set.files


@pytest.mark.django_db
def test_a_missing_file_in_its_own_workspace_still_asks_for_it_again(
    organization, workspace
):
    from simulate.services.harness_agent_versions import submitted_credentials

    ref = {
        "manager": "platform-vault",
        "key": staged_file_key(workspace),
        "version": "1",
        "purpose": "target_provider",
    }

    with pytest.raises(HostedHarnessError) as missing:
        submitted_credentials(organization, _adc_refs(ref), {}, workspace)

    assert missing.value.code == "credential_missing"
    assert missing.value.details == {"name": TARGET_GOOGLE_ADC_ALIAS, "kind": "file"}


@pytest.mark.django_db
def test_the_workspace_header_alone_scopes_staging(user, workspace):
    from django.test import RequestFactory

    from simulate.services.harness_credentials import request_scope

    request = RequestFactory().post(SECRET_FILES, HTTP_X_WORKSPACE_ID=str(workspace.id))
    request.user = user
    request.organization = user.organization

    assert request_scope(request) == (user.organization, workspace)
    bare = RequestFactory().post(SECRET_FILES)
    bare.user = user
    bare.organization = user.organization
    assert request_scope(bare) == (user.organization, None)
