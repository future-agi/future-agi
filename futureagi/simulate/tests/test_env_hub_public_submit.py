"""Tests for PF-31 public Environment Hub submissions and abuse limits."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from omega_hub.models import Publisher
from omega_hub.services import tokens as hub_tokens
from omega_hub.services.refs import semver_key
from omega_hub.throttles import HubSubmitThrottle
from simulate.models import EnvHubEntry, EnvHubVersion
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubReviewStatus,
    EnvHubVisibility,
)
from simulate.selectors.env_hub import public_versions
from simulate.services import harness_releases
from simulate.services.env_hub import packages as env_hub_packages
from simulate.services.env_hub.certification import (
    CertifierExitCode,
    complete_env_hub_job,
    start_certification_job,
)
from simulate.services.env_hub.packages import (
    PUBLIC_OPEN_SUBMISSIONS_LIMIT,
    PUBLIC_SUBMISSIONS_PER_DAY_LIMIT,
    PackageCheckId,
    PackageErrorCode,
    validate_package,
)
from simulate.services.env_hub.publishing import (
    EnvHubPublishError,
    PublishErrorCode,
    publish_version,
)
from simulate.services.harness_versioning import archives
from simulate.tests.test_env_hub_complete import (
    PLATFORM_CALLBACK_URL,
    TEMPLATE_BUILD_ID,
    TEMPLATE_REFERENCE,
    _build_complete_output,
)
from simulate.tests.test_env_hub_packages import (
    SAMPLE_RELEASE_DIGEST,
    SUBMISSIONS_URL,
    _bundle_v2_files,
    _create_org_api_key_client,
    _create_org_publisher,
    _pack_with_lock,
    _python_wheel_files,
    _release_pair_files,
    _upload_file,
)
from simulate.views.env_hub import EnvHubSubmissionView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clear_throttle_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def mock_release_storage(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", stored.__setitem__)
    monkeypatch.setattr(harness_releases, "_download", stored.__getitem__)
    monkeypatch.setattr(
        harness_releases,
        "upload_release_archive",
        lambda object_key, body: stored.__setitem__(object_key, body),
    )
    monkeypatch.setattr(
        harness_releases,
        "download_release_archive",
        lambda object_key: stored[object_key],
    )
    return stored


@pytest.fixture
def dispatch_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    from simulate.temporal import client as temporal_client

    started: list[tuple[str, str]] = []
    lock = threading.Lock()

    def _start(job_id: Any, base_url: Any, *_args: Any, **_kwargs: Any) -> str:
        with lock:
            started.append((str(job_id), str(base_url)))
        return f"hosted-harness-{job_id}"

    monkeypatch.setattr(
        temporal_client, "start_hosted_harness_gateway_workflow", _start
    )
    return started


@pytest.fixture
def org_and_workspace() -> tuple[Organization, Workspace]:
    organization = Organization.objects.create(
        name=f"EnvHubPublicOrg-{uuid.uuid4().hex[:8]}",
        display_name="Env Hub Public Org",
    )
    workspace = Workspace.objects.create(
        name=f"Default-{uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=True,
    )
    return organization, workspace


def _hub_token_client(plaintext: str) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_X_OMEGA_HUB_TOKEN=plaintext)
    return client


def _create_admin_with_hub_token(
    organization: Organization,
    workspace: Workspace,
    publisher: Publisher,
    *,
    prefix: str = "pub-admin",
) -> tuple[Any, Any, str, APIClient]:
    admin_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix=prefix,
    )
    token_obj, plaintext = hub_tokens.create_token(admin_user, publisher, "cli-public")
    return admin_user, token_obj, plaintext, _hub_token_client(plaintext)


def _create_public_version_row(
    publisher: Publisher,
    *,
    name: str,
    version: str,
    certification_status: str = EnvHubCertification.PENDING.value,
    review_status: str = EnvHubReviewStatus.PENDING.value,
    published_at: Any = None,
    created_at: Any = None,
    visibility: str = EnvHubVisibility.PUBLIC.value,
    owner_org: Organization | None = None,
) -> EnvHubVersion:
    entry, _ = EnvHubEntry.no_workspace_objects.get_or_create(
        publisher=publisher,
        name=name,
        defaults={
            "visibility": visibility,
            "owner_org": owner_org
            if visibility == EnvHubVisibility.PRIVATE.value
            else None,
            "owner_workspace": None,
            "title": name.replace("-", " ").title(),
            "summary": "Test hub entry.",
            "status": EnvHubEntryStatus.LISTED.value,
        },
    )
    is_certified = certification_status == EnvHubCertification.CERTIFIED.value
    row = EnvHubVersion.objects.create(
        entry=entry,
        version=version,
        semver_key=semver_key(version),
        package_digest="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
        archive_sha256="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex,
        packaging_kind=EnvHubPackaging.PYTHON_WHEEL.value,
        runtime_kind="env_package_world",
        license_spdx="Apache-2.0",
        license_notice="Apache-2.0 Notice",
        commercial_safe=True,
        byo_only=False,
        domain="operations_simulation",
        modalities=["text", "tool"],
        task_count=10,
        split_counts={"train": 8, "test": 2},
        certification_status=certification_status,
        review_status=review_status,
        certified_at=timezone.now() if is_certified else None,
        environment_digest=("sha256:" + ("a" * 64)) if is_certified else "",
        suite_digest=("sha256:" + ("b" * 64)) if is_certified else "",
        answer_exposure=EnvHubAnswerExposure.WITHHELD.value,
        withheld_globs=["src/parcel_desk/held/**"],
        published_at=published_at,
    )
    if created_at is not None:
        EnvHubVersion.all_objects.filter(pk=row.pk).update(created_at=created_at)
        row.refresh_from_db()
    return row


# --- 1. Feature flags -------------------------------------------------------------------------


def test_public_publish_flag_defaults_off() -> None:
    assert settings.ENV_HUB_PUBLIC_PUBLISH is False


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_public_submission_returns_404_when_public_flag_off(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_org_publisher(organization, handle="acme")
    _, _, _, token_client = _create_admin_with_hub_token(
        organization, workspace, publisher
    )
    archive = _pack_with_lock(_python_wheel_files(handle="acme"))

    clients = [
        _admin_client(organization, workspace),
        token_client,
        _create_org_api_key_client(organization, workspace, key_type="user"),
        _create_org_api_key_client(organization, workspace, key_type="system"),
    ]
    for client in clients:
        response = client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0


@override_settings(ENV_HUB_PRIVATE_PUBLISH=False, ENV_HUB_PUBLIC_PUBLISH=True)
def test_public_submission_returns_404_when_private_flag_off_even_if_public_flag_on(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_org_publisher(organization, handle="acme")
    _, _, _, token_client = _create_admin_with_hub_token(
        organization, workspace, publisher
    )
    archive = _pack_with_lock(_python_wheel_files(handle="acme"))

    clients = [
        APIClient(),
        _admin_client(organization, workspace),
        token_client,
    ]
    with CaptureQueriesContext(connection) as captured:
        for client in clients:
            response = client.post(
                SUBMISSIONS_URL,
                {
                    "file": _upload_file(archive),
                    "visibility": EnvHubVisibility.PUBLIC.value,
                },
                format="multipart",
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND

    assert len(captured.captured_queries) == 0
    assert mock_release_storage == {}


# --- 2. Authentication & publisher authorization ----------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_session_admin_can_submit_public_package(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    archive = _pack_with_lock(_python_wheel_files(handle="acme", name="public-desk"))

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
    body = response.json()
    assert body["visibility"] == EnvHubVisibility.PUBLIC.value
    assert body["certification_status"] == EnvHubCertification.PENDING.value

    version = EnvHubVersion.no_workspace_objects.select_related("entry").get(
        id=body["id"]
    )
    assert version.entry.visibility == EnvHubVisibility.PUBLIC.value
    assert version.entry.owner_org is None
    assert version.entry.owner_workspace is None
    assert version.review_status == EnvHubReviewStatus.PENDING.value
    assert version.published_at is None
    assert version.object_key.startswith(f"harness-releases/{organization.id}/")
    assert version.object_key in mock_release_storage
    assert not public_versions().filter(id=version.id).exists()


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_hub_token_can_submit_and_poll_public_package_without_workspace_session(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    target_org, _ = org_and_workspace
    publisher = _create_org_publisher(target_org, handle="token-org")

    # User's primary org is a different org, and they have NO workspace membership in target_org;
    # they only hold an Org Admin membership in target_org plus a HubToken for @token-org.
    other_org = Organization.objects.create(
        name=f"OtherPrimary-{uuid.uuid4().hex[:6]}", display_name="Other Primary"
    )
    other_ws = Workspace.objects.create(
        name="Other WS", organization=other_org, is_default=True
    )
    viewer_in_other_org = _make_workspace_user(
        other_org,
        other_ws,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="token-only-admin",
    )
    OrganizationMembership.objects.create(
        user=viewer_in_other_org,
        organization=target_org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )
    _, plaintext = hub_tokens.create_token(viewer_in_other_org, publisher, "ci-push")
    token_client = _hub_token_client(plaintext)

    archive = _pack_with_lock(
        _python_wheel_files(handle="token-org", name="token-public-env")
    )
    response = token_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
    submission_id = response.json()["id"]

    version = EnvHubVersion.no_workspace_objects.select_related("entry").get(
        id=submission_id
    )
    assert version.entry.visibility == EnvHubVisibility.PUBLIC.value
    assert version.entry.owner_org is None
    assert version.entry.owner_workspace is None
    assert version.object_key.startswith(f"harness-releases/{target_org.id}/")
    assert version.review_status == EnvHubReviewStatus.PENDING.value
    assert version.submitted_by_id == viewer_in_other_org.pk

    status_resp = token_client.get(f"/simulate/api/hub/submissions/{submission_id}/")
    assert status_resp.status_code == status.HTTP_200_OK, status_resp.json()
    assert status_resp.json()["id"] == submission_id


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_hub_token_wrong_publisher_malformed_and_revoked_are_refused(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    pub_a = _create_org_publisher(organization, handle="pub-alpha")
    other_org = Organization.objects.create(
        name=f"BetaOrg-{uuid.uuid4().hex[:6]}", display_name="Beta Org"
    )
    _create_org_publisher(other_org, handle="pub-beta")

    admin_user, token_obj, _, token_client = _create_admin_with_hub_token(
        organization, workspace, pub_a
    )

    # 1. Token for @pub-alpha pushing manifest for @pub-beta -> 403 publisher_forbidden.
    other_archive = _pack_with_lock(
        _python_wheel_files(handle="pub-beta", name="wrong-target")
    )
    wrong_pub_resp = token_client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(other_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert wrong_pub_resp.status_code == status.HTTP_403_FORBIDDEN
    assert wrong_pub_resp.json()["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value

    # 2. Malformed HubToken -> 401.
    bad_client = _hub_token_client("not-a-valid-token")
    own_archive = _pack_with_lock(
        _python_wheel_files(handle="pub-alpha", name="alpha-env")
    )
    bad_resp = bad_client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(own_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert bad_resp.status_code == status.HTTP_401_UNAUTHORIZED

    # 3. Revoked HubToken -> 401.
    hub_tokens.revoke_token(admin_user, token_obj.pk)
    revoked_resp = token_client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(own_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert revoked_resp.status_code == status.HTTP_401_UNAUTHORIZED

    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_all_org_api_keys_are_refused_on_public_submissions(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    from types import SimpleNamespace

    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    owner_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="public-key-owner",
    )
    archive = _pack_with_lock(_python_wheel_files(handle="acme", name="orgkey-env"))

    # 1. System org API key -> refused 403.
    system_client = _create_org_api_key_client(
        organization, workspace, user=owner_user, key_type="system"
    )
    sys_resp = system_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    assert sys_resp.status_code == status.HTTP_403_FORBIDDEN
    assert sys_resp.json()["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value

    # 2. Person-bound user org API key (even Owner!) -> refused 403 on public.
    user_key_client = _create_org_api_key_client(
        organization, workspace, user=owner_user, key_type="user"
    )
    user_key_resp = user_key_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    assert user_key_resp.status_code == status.HTTP_403_FORBIDDEN
    assert user_key_resp.json()["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value

    # 3. Minter-bound org API key -> refused 403 on public.
    factory = APIRequestFactory()
    view = EnvHubSubmissionView.as_view()
    minter_req = factory.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    minter_req.organization = organization
    minter_req.workspace = workspace
    minter_req.org_api_key = SimpleNamespace(
        type="coding_agent",
        user_id=None,
        minted_by_id=owner_user.pk,
        organization_id=organization.id,
    )
    force_authenticate(minter_req, user=owner_user)
    minter_resp = view(minter_req)
    assert minter_resp.status_code == status.HTTP_403_FORBIDDEN
    assert minter_resp.data["code"] == PackageErrorCode.PUBLISHER_FORBIDDEN.value

    assert mock_release_storage == {}
    assert EnvHubVersion.no_workspace_objects.count() == 0

    # Confirm the same user-bound org API key still succeeds for PRIVATE visibility.
    priv_resp = user_key_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PRIVATE.value},
        format="multipart",
    )
    assert priv_resp.status_code == status.HTTP_202_ACCEPTED


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_anonymous_viewer_member_and_other_org_refused_on_public_submission(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    archive = _pack_with_lock(_python_wheel_files(handle="acme"))

    assert (
        APIClient()
        .post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        .status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        _viewer_client(organization, workspace)
        .post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        .status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        _member_client(organization, workspace)
        .post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        .status_code
        == status.HTTP_403_FORBIDDEN
    )
    other_org = Organization.objects.create(
        name=f"OtherOrg-{uuid.uuid4().hex[:6]}", display_name="Other"
    )
    other_ws = Workspace.objects.create(
        name="Default", organization=other_org, is_default=True
    )
    assert (
        _admin_client(other_org, other_ws)
        .post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        .status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert mock_release_storage == {}


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_user_kind_and_inactive_publishers_are_refused_on_public_submission(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    admin_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="personal-public",
    )
    personal_pub = Publisher.objects.create(
        handle="alice-solo",
        kind=Publisher.Kind.USER,
        owner_user=admin_user,
        display_name="Alice Solo",
    )
    _, personal_token = hub_tokens.create_token(admin_user, personal_pub, "personal")

    personal_archive = _pack_with_lock(_python_wheel_files(handle="alice-solo"))
    for client in (
        _jwt_client(admin_user, organization, workspace),
        _hub_token_client(personal_token),
    ):
        resp = client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(personal_archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert resp.json()["code"] == PackageErrorCode.USER_PUBLISHER_NOT_ALLOWED.value

    # Suspended and erased org publishers are refused.
    suspended_pub = _create_org_publisher(
        organization, handle="suspended-co", suspended_at=timezone.now()
    )
    erased_pub = _create_org_publisher(organization, handle="erased-co")
    erased_pub.erased_at = timezone.now()
    erased_pub.save(update_fields=["erased_at"])

    session_client = _jwt_client(admin_user, organization, workspace)
    for inactive_pub in (suspended_pub, erased_pub):
        archive = _pack_with_lock(_python_wheel_files(handle=inactive_pub.handle))
        resp = session_client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert resp.json()["code"] == PackageErrorCode.PUBLISHER_INACTIVE.value

    assert mock_release_storage == {}


# --- 3. S7: no agent code on public submissions -----------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
@pytest.mark.parametrize(
    "agent_case",
    [
        "bundle_v2_kind",
        "embedded_bundle_v2_manifest",
        "env_json_source_ref",
        "release_json_source_ref",
        "env_json_customer_source_handler",
        "release_json_customer_source_handler",
    ],
)
def test_public_submission_refuses_agent_code_under_s7(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    agent_case: str,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    if agent_case == "bundle_v2_kind":
        files = _bundle_v2_files(handle="acme", package_license="Apache-2.0")
    elif agent_case == "embedded_bundle_v2_manifest":
        files = _release_pair_files(
            handle="acme",
            extra_files={
                "bundle.json": json.dumps(
                    {"schema_version": "futureagi.environment-bundle.v2"}
                ).encode("utf-8")
            },
        )
    elif agent_case == "env_json_source_ref":
        files = _release_pair_files(
            handle="acme",
            environment_json={
                "schema_version": "futureagi.environment-release.v1",
                "digest": SAMPLE_RELEASE_DIGEST,
                "name": "retail-pair",
                "handlers": {"find_order": {"mode": "environment"}},
                "source": {"digest": "sha256:" + ("9" * 64)},
                "files": [],
            },
        )
    elif agent_case == "release_json_source_ref":
        files = _release_pair_files(
            handle="acme",
            extra_files={
                "environment/release.json": json.dumps(
                    {
                        "schema_version": "futureagi.environment-release.v1",
                        "digest": SAMPLE_RELEASE_DIGEST,
                        "name": "retail-pair",
                        "handlers": {"find_order": {"mode": "environment"}},
                        "source": "agent_src",
                        "files": [],
                    }
                ).encode("utf-8")
            },
        )
    elif agent_case == "env_json_customer_source_handler":
        files = _release_pair_files(
            handle="acme",
            environment_json={
                "schema_version": "futureagi.environment-release.v1",
                "digest": SAMPLE_RELEASE_DIGEST,
                "name": "retail-pair",
                "handlers": {"find_order": {"mode": "customer_source"}},
                "source": None,
                "files": [],
            },
        )
    elif agent_case == "release_json_customer_source_handler":
        files = _release_pair_files(
            handle="acme",
            extra_files={
                "environment/release.json": json.dumps(
                    {
                        "schema_version": "futureagi.environment-release.v1",
                        "digest": SAMPLE_RELEASE_DIGEST,
                        "name": "retail-pair",
                        "handlers": [{"name": "find_order", "mode": "customer_source"}],
                        "source": None,
                        "files": [],
                    }
                ).encode("utf-8")
            },
        )
    else:
        raise AssertionError(agent_case)

    response = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(archives.pack_archive(files)),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    payload = response.json()
    assert payload["code"] == PackageErrorCode.PACKAGE_CONTAINS_AGENT.value
    assert payload["check"] == PackageCheckId.S7.value
    assert mock_release_storage == {}


# --- 4. Native observation phases refused on public submissions -------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
@pytest.mark.parametrize(
    ("case_name", "extra_files", "env_override"),
    [
        (
            "env_observation_mode_native",
            {},
            {
                "schema_version": "futureagi.environment-release.v1",
                "digest": SAMPLE_RELEASE_DIGEST,
                "name": "retail-pair",
                "handlers": {"find_order": {"mode": "environment"}},
                "source": None,
                "metadata": {"observation_mode": "native"},
                "files": [],
            },
        ),
        (
            "release_runtime_metadata_native",
            {
                "environment/release.json": json.dumps(
                    {
                        "schema_version": "futureagi.environment-release.v1",
                        "digest": SAMPLE_RELEASE_DIGEST,
                        "name": "retail-pair",
                        "handlers": {"find_order": {"mode": "environment"}},
                        "source": None,
                        "runtime": {"metadata": {"observation_mode": "native"}},
                        "files": [],
                    }
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "suite_native_observation_flag",
            {
                "suite.json": json.dumps(
                    {
                        "schema_version": "futureagi.suite-release.v1",
                        "name": "retail_suite",
                        "native_observation": True,
                        "scenarios": [],
                    }
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "suite_phase_kind_native_observation",
            {
                "suite.json": json.dumps(
                    {
                        "schema_version": "futureagi.suite-release.v1",
                        "name": "retail_suite",
                        "phases": [{"name": "observe", "kind": "native_observation"}],
                        "scenarios": [],
                    }
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "suite_phase_observation_with_native_mode",
            {
                "suite.json": json.dumps(
                    {
                        "schema_version": "futureagi.suite-release.v1",
                        "name": "retail_suite",
                        "phases": [{"kind": "observation", "mode": "native"}],
                        "scenarios": [],
                    }
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "suite_observation_phases_native",
            {
                "suite.json": json.dumps(
                    {
                        "schema_version": "futureagi.suite-release.v1",
                        "name": "retail_suite",
                        "observation_phases": ["native"],
                        "scenarios": [],
                    }
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "suite_native_observation_phases_bool",
            {
                "suite.json": json.dumps(
                    {
                        "schema_version": "futureagi.suite-release.v1",
                        "name": "retail_suite",
                        "native_observation_phases": True,
                        "scenarios": [],
                    }
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "suite_state_native_observation",
            {
                "suite.json": json.dumps(
                    {
                        "schema_version": "futureagi.suite-release.v1",
                        "name": "retail_suite",
                        "state": {"kind": "native_observation"},
                        "scenarios": [],
                    }
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "contract_runtime_observations_non_empty",
            {
                "contract.json": json.dumps(
                    {
                        "runtime": {
                            "observations": {
                                "order_status": {"method": "GET", "path": "/orders"}
                            }
                        }
                    }
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "observations_json_non_empty",
            {
                "observations.json": json.dumps(
                    {"order_status": {"method": "GET", "path": "/orders"}}
                ).encode("utf-8"),
            },
            None,
        ),
        (
            "scenario_json_observation_mode_native",
            {
                "scenarios/s1/scenario.json": json.dumps(
                    {
                        "id": "s1",
                        "split": "train",
                        "observation_mode": "native",
                    }
                ).encode("utf-8"),
            },
            None,
        ),
    ],
)
def test_public_submission_refuses_native_observation_phases(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    case_name: str,
    extra_files: dict[str, bytes],
    env_override: dict[str, Any] | None,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    files = _release_pair_files(
        handle="acme",
        name="obs-env",
        environment_json=env_override,
        extra_files=extra_files,
    )
    archive = archives.pack_archive(files)

    response = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, case_name
    payload = response.json()
    assert payload["code"] == PackageErrorCode.NATIVE_OBSERVATION_NOT_ALLOWED.value
    assert payload["check"] == PackageCheckId.S7.value
    assert mock_release_storage == {}

    # Private validation is unaffected by the public-only native observation restriction.
    private_validated = validate_package(
        archive, visibility=EnvHubVisibility.PRIVATE, check_blocklist=False
    )
    assert private_validated.packaging_kind is EnvHubPackaging.RELEASE_PAIR


# --- 5. Abuse limits: HubSubmitThrottle (30/hr), 10/day, 3 open ------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_hub_submit_throttle_enforced_before_archive_parsing(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert HubSubmitThrottle.rate == "30/hour"
    monkeypatch.setattr(HubSubmitThrottle, "rate", "2/hour")

    organization, workspace = org_and_workspace
    _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    first_archive = _pack_with_lock(
        _python_wheel_files(handle="acme", name="throttle-a", version="1.0.0")
    )
    second_archive = _pack_with_lock(
        _python_wheel_files(handle="acme", name="throttle-b", version="1.0.0")
    )
    third_archive = b"not-even-a-gzip-archive"

    with patch.object(
        env_hub_packages, "validate_package", wraps=env_hub_packages.validate_package
    ) as validate_spy:
        r1 = client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(first_archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        r2 = client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(second_archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )
        r3 = client.post(
            SUBMISSIONS_URL,
            {
                "file": _upload_file(third_archive),
                "visibility": EnvHubVisibility.PUBLIC.value,
            },
            format="multipart",
        )

    assert r1.status_code == status.HTTP_202_ACCEPTED
    assert r2.status_code == status.HTTP_202_ACCEPTED
    assert r3.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert "Retry-After" in r3.headers
    # Archive parsing never ran on the throttled 3rd request.
    assert validate_spy.call_count == 2

    # Private submissions are not blocked by HubSubmitThrottle.
    priv_archive = _pack_with_lock(
        _python_wheel_files(handle="acme", name="private-unthrottled", version="1.0.0")
    )
    priv_resp = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(priv_archive)},
        format="multipart",
    )
    assert priv_resp.status_code == status.HTTP_202_ACCEPTED


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_per_publisher_daily_limit_of_10_public_submissions(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    assert PUBLIC_SUBMISSIONS_PER_DAY_LIMIT == 10

    organization, workspace = org_and_workspace
    publisher = _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    # Seed 9 completed/rejected public submissions today (not open, so only daily limit applies),
    # plus 2 from yesterday (outside UTC day boundary) and 4 private submissions today.
    yesterday = timezone.now().replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(seconds=10)
    for index in range(9):
        _create_public_version_row(
            publisher,
            name="daily-env",
            version=f"1.0.{index}",
            certification_status=EnvHubCertification.REJECTED.value,
            review_status=EnvHubReviewStatus.NONE.value,
        )
    for index in range(2):
        _create_public_version_row(
            publisher,
            name="yesterday-env",
            version=f"1.0.{index}",
            certification_status=EnvHubCertification.REJECTED.value,
            review_status=EnvHubReviewStatus.NONE.value,
            created_at=yesterday,
        )
    for index in range(4):
        _create_public_version_row(
            publisher,
            name="private-today",
            version=f"1.0.{index}",
            visibility=EnvHubVisibility.PRIVATE.value,
            owner_org=organization,
            certification_status=EnvHubCertification.PENDING.value,
            review_status=EnvHubReviewStatus.NONE.value,
        )

    # 10th public submission today succeeds.
    tenth_archive = _pack_with_lock(
        _python_wheel_files(handle="acme", name="daily-env", version="2.0.0")
    )
    tenth_resp = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(tenth_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert tenth_resp.status_code == status.HTTP_202_ACCEPTED, tenth_resp.json()

    # 11th public submission today is refused with 429 daily_submission_limit.
    eleventh_archive = _pack_with_lock(
        _python_wheel_files(handle="acme", name="daily-env", version="2.1.0")
    )
    eleventh_resp = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(eleventh_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert eleventh_resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert eleventh_resp.json()["code"] == PackageErrorCode.DAILY_SUBMISSION_LIMIT.value

    # Another publisher is unaffected.
    other_org = Organization.objects.create(
        name=f"OtherDaily-{uuid.uuid4().hex[:6]}", display_name="Other Daily"
    )
    other_ws = Workspace.objects.create(
        name="Default", organization=other_org, is_default=True
    )
    _create_org_publisher(other_org, handle="otherco")
    other_archive = _pack_with_lock(
        _python_wheel_files(handle="otherco", name="other-env", version="1.0.0")
    )
    other_resp = _admin_client(other_org, other_ws).post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(other_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert other_resp.status_code == status.HTTP_202_ACCEPTED


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_per_publisher_open_limit_of_3_and_terminal_states_do_not_count(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    assert PUBLIC_OPEN_SUBMISSIONS_LIMIT == 3

    organization, workspace = org_and_workspace
    publisher = _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)
    now = timezone.now()

    # Non-open rows that MUST NOT count toward the 3-open limit:
    # 1. Certification rejected (even if review_status was left PENDING).
    _create_public_version_row(
        publisher,
        name="closed-envs",
        version="1.0.0",
        certification_status=EnvHubCertification.REJECTED.value,
        review_status=EnvHubReviewStatus.PENDING.value,
        created_at=now - timedelta(days=1),
    )
    # 2. Certified, review rejected.
    _create_public_version_row(
        publisher,
        name="closed-envs",
        version="1.0.1",
        certification_status=EnvHubCertification.CERTIFIED.value,
        review_status=EnvHubReviewStatus.REJECTED.value,
        created_at=now - timedelta(days=1),
    )
    # 3. Certified, review approved and published.
    _create_public_version_row(
        publisher,
        name="closed-envs",
        version="1.0.2",
        certification_status=EnvHubCertification.CERTIFIED.value,
        review_status=EnvHubReviewStatus.APPROVED.value,
        published_at=now - timedelta(days=1),
        created_at=now - timedelta(days=1),
    )
    # 4. Private pending submission.
    _create_public_version_row(
        publisher,
        name="private-open",
        version="1.0.0",
        visibility=EnvHubVisibility.PRIVATE.value,
        owner_org=organization,
        certification_status=EnvHubCertification.PENDING.value,
        review_status=EnvHubReviewStatus.NONE.value,
    )

    # Create 3 open public submissions across all three open states:
    open_pending = _create_public_version_row(
        publisher,
        name="open-a",
        version="1.0.0",
        certification_status=EnvHubCertification.PENDING.value,
        review_status=EnvHubReviewStatus.PENDING.value,
        created_at=now - timedelta(days=1),
    )
    _create_public_version_row(
        publisher,
        name="open-b",
        version="1.0.0",
        certification_status=EnvHubCertification.CERTIFYING.value,
        review_status=EnvHubReviewStatus.PENDING.value,
        created_at=now - timedelta(days=1),
    )
    open_in_review = _create_public_version_row(
        publisher,
        name="open-c",
        version="1.0.0",
        certification_status=EnvHubCertification.CERTIFIED.value,
        review_status=EnvHubReviewStatus.PENDING.value,
        published_at=None,
        created_at=now - timedelta(days=1),
    )

    # 4th open public submission is refused with 429 too_many_open_submissions.
    fourth_archive = _pack_with_lock(
        _python_wheel_files(handle="acme", name="open-d", version="1.0.0")
    )
    refused = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(fourth_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == PackageErrorCode.TOO_MANY_OPEN_SUBMISSIONS.value
    assert mock_release_storage == {}

    # Rejecting one in review frees an open slot -> next submission succeeds.
    open_in_review.review_status = EnvHubReviewStatus.REJECTED.value
    open_in_review.save(update_fields=["review_status", "updated_at"])

    accepted = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(fourth_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert accepted.status_code == status.HTTP_202_ACCEPTED, accepted.json()

    # Now back at 3 open -> next is refused until another closes via certification rejection.
    fifth_archive = _pack_with_lock(
        _python_wheel_files(handle="acme", name="open-e", version="1.0.0")
    )
    refused_again = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(fifth_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert refused_again.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    open_pending.certification_status = EnvHubCertification.REJECTED.value
    open_pending.save(update_fields=["certification_status", "updated_at"])

    accepted_again = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(fifth_archive),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert accepted_again.status_code == status.HTTP_202_ACCEPTED


@pytest.mark.django_db(transaction=True)
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_concurrent_public_submissions_enforce_open_limit_via_publisher_lock(
    monkeypatch: pytest.MonkeyPatch,
    dispatch_spy: list[tuple[str, str]],
) -> None:
    organization = Organization.objects.create(
        name=f"ConcurrentPubOrg-{uuid.uuid4().hex[:8]}",
        display_name="Concurrent Public Org",
    )
    workspace = Workspace.objects.create(
        name="Default",
        organization=organization,
        is_default=True,
    )
    publisher = _create_org_publisher(organization, handle="racepub")
    _, _, plaintext, _ = _create_admin_with_hub_token(
        organization, workspace, publisher, prefix="race-pub"
    )

    # Pre-seed 2 open public submissions so only 1 slot remains.
    for index in range(2):
        _create_public_version_row(
            publisher,
            name=f"seeded-open-{index}",
            version="1.0.0",
            certification_status=EnvHubCertification.PENDING.value,
            review_status=EnvHubReviewStatus.PENDING.value,
        )

    stored: dict[str, bytes] = {}
    monkeypatch.setattr(
        harness_releases,
        "upload_release_archive",
        lambda object_key, body: stored.__setitem__(object_key, body),
    )

    archive_one = _pack_with_lock(
        _python_wheel_files(handle="racepub", name="race-one", version="1.0.0")
    )
    archive_two = _pack_with_lock(
        _python_wheel_files(handle="racepub", name="race-two", version="1.0.0")
    )
    barrier = threading.Barrier(2)
    statuses: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def _push(archive_bytes: bytes) -> None:
        close_old_connections()
        try:
            client = _hub_token_client(plaintext)
            barrier.wait(timeout=10)
            resp = client.post(
                SUBMISSIONS_URL,
                {
                    "file": _upload_file(archive_bytes),
                    "visibility": EnvHubVisibility.PUBLIC.value,
                },
                format="multipart",
            )
            with lock:
                statuses.append(resp.status_code)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
        finally:
            close_old_connections()

    threads = [
        threading.Thread(target=_push, args=(archive_one,)),
        threading.Thread(target=_push, args=(archive_two,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert sorted(statuses) == [
        status.HTTP_202_ACCEPTED,
        status.HTTP_429_TOO_MANY_REQUESTS,
    ]
    assert (
        EnvHubVersion.no_workspace_objects.filter(
            entry__publisher=publisher,
            entry__visibility=EnvHubVisibility.PUBLIC.value,
            certification_status__in=(
                EnvHubCertification.PENDING.value,
                EnvHubCertification.CERTIFYING.value,
            ),
        ).count()
        == PUBLIC_OPEN_SUBMISSIONS_LIMIT
    )
    assert len(dispatch_spy) == 1


# --- 6. Private-name conflict (XE-12) ---------------------------------------------------------


@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=True)
def test_public_push_under_existing_private_name_is_refused_with_409(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_org_publisher(organization, handle="acme")
    client = _admin_client(organization, workspace)

    private_archive = _pack_with_lock(
        _python_wheel_files(handle="acme", name="retail", version="1.0.0")
    )
    priv_resp = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(private_archive),
            "visibility": EnvHubVisibility.PRIVATE.value,
        },
        format="multipart",
    )
    assert priv_resp.status_code == status.HTTP_202_ACCEPTED
    stored_before = dict(mock_release_storage)

    # Pushing publicly under the same @acme/retail name is refused with 409.
    public_same_name = _pack_with_lock(
        _python_wheel_files(handle="acme", name="retail", version="1.1.0")
    )
    conflict_resp = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(public_same_name),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert conflict_resp.status_code == status.HTTP_409_CONFLICT
    payload = conflict_resp.json()
    assert payload["code"] == PackageErrorCode.ENTRY_VISIBILITY_CONFLICT.value
    assert "different name" in payload["message"].lower()
    assert mock_release_storage == stored_before

    entry = EnvHubEntry.no_workspace_objects.get(publisher=publisher, name="retail")
    assert entry.visibility == EnvHubVisibility.PRIVATE.value
    assert entry.owner_org_id == organization.id

    # Pushing publicly under a different name succeeds.
    public_new_name = _pack_with_lock(
        _python_wheel_files(handle="acme", name="retail-public", version="1.0.0")
    )
    ok_resp = client.post(
        SUBMISSIONS_URL,
        {
            "file": _upload_file(public_new_name),
            "visibility": EnvHubVisibility.PUBLIC.value,
        },
        format="multipart",
    )
    assert ok_resp.status_code == status.HTTP_202_ACCEPTED, ok_resp.json()


# --- 7. Certified community version waits in review and is not public -------------------------


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    ENV_HUB_PUBLIC_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_certified_community_version_waits_in_review_and_is_not_public(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace
    publisher = _create_org_publisher(
        organization, handle="community-co", tier=Publisher.Tier.COMMUNITY
    )
    _, _, _, token_client = _create_admin_with_hub_token(
        organization, workspace, publisher
    )
    archive = _pack_with_lock(
        _python_wheel_files(handle="community-co", name="parcel-desk", version="1.0.0")
    )

    submit_resp = token_client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    assert submit_resp.status_code == status.HTTP_202_ACCEPTED, submit_resp.json()
    version = EnvHubVersion.no_workspace_objects.select_related(
        "entry", "entry__publisher"
    ).get(id=submit_resp.json()["id"])
    assert version.certification_status == EnvHubCertification.PENDING.value
    assert version.review_status == EnvHubReviewStatus.PENDING.value
    assert version.published_at is None

    # Complete certification: community version is certified, still pending review, and NOT public.
    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "community_cert_out"
    _build_complete_output(output_dir, version)
    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )
    assert settled.state == settled.State.COMPLETED

    version.refresh_from_db()
    version.entry.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.review_status == EnvHubReviewStatus.PENDING.value
    assert version.published_at is None
    assert version.entry.latest_version is None
    assert not public_versions().filter(id=version.id).exists()

    # publish_version refuses while review_status is PENDING or REJECTED.
    with pytest.raises(EnvHubPublishError) as pending_err:
        publish_version(version)
    assert pending_err.value.code is PublishErrorCode.REVIEW_REQUIRED
    version.refresh_from_db()
    assert version.published_at is None
    assert not public_versions().filter(id=version.id).exists()

    version.review_status = EnvHubReviewStatus.REJECTED.value
    version.save(update_fields=["review_status", "updated_at"])
    with pytest.raises(EnvHubPublishError) as rejected_err:
        publish_version(version)
    assert rejected_err.value.code is PublishErrorCode.REVIEW_REQUIRED

    # Once approved in review, publish_version succeeds and version becomes public.
    version.review_status = EnvHubReviewStatus.APPROVED.value
    version.save(update_fields=["review_status", "updated_at"])
    publish_version(version)
    version.refresh_from_db()
    version.entry.refresh_from_db()
    assert version.published_at is not None
    assert version.entry.latest_version_id == version.id
    assert public_versions().filter(id=version.id).exists()


@override_settings(
    ENV_HUB_PRIVATE_PUBLISH=True,
    ENV_HUB_PUBLIC_PUBLISH=True,
    HARNESS_PUBLIC_BASE_URL=PLATFORM_CALLBACK_URL,
    ALK_E2B_TEMPLATE_REFERENCE=TEMPLATE_REFERENCE,
    ALK_E2B_TEMPLATE_BUILD_ID=TEMPLATE_BUILD_ID,
)
def test_verified_public_submission_sets_review_none_and_publishes_on_certification(
    org_and_workspace: tuple[Organization, Workspace],
    mock_release_storage: dict[str, bytes],
    tmp_path: Path,
) -> None:
    organization, workspace = org_and_workspace
    _create_org_publisher(
        organization, handle="verified-co", tier=Publisher.Tier.VERIFIED
    )
    client = _admin_client(organization, workspace)
    archive = _pack_with_lock(
        _python_wheel_files(handle="verified-co", name="parcel-desk", version="1.0.0")
    )

    submit_resp = client.post(
        SUBMISSIONS_URL,
        {"file": _upload_file(archive), "visibility": EnvHubVisibility.PUBLIC.value},
        format="multipart",
    )
    assert submit_resp.status_code == status.HTTP_202_ACCEPTED, submit_resp.json()
    version = EnvHubVersion.no_workspace_objects.select_related(
        "entry", "entry__publisher"
    ).get(id=submit_resp.json()["id"])
    assert version.review_status == EnvHubReviewStatus.NONE.value

    job = start_certification_job(version, dispatch=False)
    output_dir = tmp_path / "verified_cert_out"
    _build_complete_output(output_dir, version)
    settled = complete_env_hub_job(
        job, output_dir, exit_code=CertifierExitCode.CERTIFIED
    )
    assert settled.state == settled.State.COMPLETED

    version.refresh_from_db()
    assert version.certification_status == EnvHubCertification.CERTIFIED.value
    assert version.review_status == EnvHubReviewStatus.NONE.value
    assert version.published_at is not None
    assert public_versions().filter(id=version.id).exists()
