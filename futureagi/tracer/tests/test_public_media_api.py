# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Endpoint tests for the public media read API.

``GET /tracer/public/v1/projects/<project_id>/media/<media_id>/`` returns the
metadata of one offloaded media item of the project and a short-lived signed
download link, for API-key callers. Anything outside the key's organization,
workspace or the project answers the same 404 as a missing item.
"""

import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tracer.models.observe_media import ObserveMedia
from tracer.tests.test_public_api_viewer_write import _mint, _person

# Fixtures and helpers shared with the rest of the public query API tests.
from tracer.tests.test_public_query_api import (  # noqa: F401
    _project,
    api_key,
    key_client,
)

BASE = "/tracer/public/v1/projects"
SIGN = "tracer.views.public_media.presign_media_url"
SIGNED = "https://storage.example/signed?sig=abc"
NOT_FOUND = "Media not found."
UNAVAILABLE = "Media is temporarily unavailable."
BUCKET = "private-media-bucket"
STORAGE_KEY = "observe-media/secret-prefix/0123abcd.png"


def _url(project, media_id):
    return f"{BASE}/{project.id}/media/{media_id}/"


def _media(project, mime_type="image/png", size_bytes=2048, **extra):
    return ObserveMedia.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        mime_type=mime_type,
        size_bytes=size_bytes,
        storage_key=extra.pop("storage_key", STORAGE_KEY),
        **extra,
    )


@pytest.fixture
def project(organization, workspace):
    return _project(organization, workspace, "Public Media")


@pytest.fixture
def member(organization, workspace, user):
    return _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)


@pytest.fixture
def viewer(organization, workspace, user):
    return _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)


class TestReadMedia:
    def test_full_key_gets_metadata_and_download_url(
        self, key_client, project, monkeypatch
    ):
        monkeypatch.setenv("OBSERVE_MEDIA_URL_TTL_SECONDS", "120")
        media = _media(project)
        before = timezone.now().replace(microsecond=0)
        with patch(SIGN, return_value=SIGNED) as sign:
            response = key_client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["id"] == str(media.id)
        assert body["content_type"] == "image/png"
        assert body["size_bytes"] == 2048
        assert body["download_url"] == SIGNED
        assert body["created_at"]
        after = timezone.now()
        expires_at = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
        # Dated from before signing, to the second, so never past the link.
        assert expires_at.microsecond == 0
        assert before + timedelta(seconds=120) <= expires_at
        assert expires_at <= after + timedelta(seconds=120)
        assert sign.call_args.args == (STORAGE_KEY, 120)

    def test_observe_read_key_gets_the_media(
        self, member, organization, workspace, project
    ):
        key = _mint(member, organization, workspace, scope="observe:read")
        media = _media(project)
        with patch(SIGN, return_value=SIGNED):
            response = key.client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["download_url"] == SIGNED

    def test_viewer_key_can_read(self, viewer, organization, workspace, project):
        key = _mint(viewer, organization, workspace)
        media = _media(project)
        with patch(SIGN, return_value=SIGNED):
            response = key.client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_200_OK, response.content

    def test_link_lifetime_is_never_longer_than_the_in_app_one(
        self, key_client, project, monkeypatch
    ):
        monkeypatch.setenv("OBSERVE_MEDIA_URL_TTL_SECONDS", "99999")
        media = _media(project)
        with patch(SIGN, return_value=SIGNED) as sign:
            response = key_client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_200_OK, response.content
        assert sign.call_args.args[1] == 3600


class TestScoping:
    def test_key_pinned_to_another_workspace_cannot_read_this_project(
        self, organization, user, project
    ):
        elsewhere = Workspace.no_workspace_objects.create(
            name="Media Elsewhere",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        person = _person(organization, elsewhere, Level.MEMBER, Level.WORKSPACE_MEMBER)
        key = _mint(person, organization, elsewhere, workspace_id=str(elsewhere.id))
        assert key.row.workspace_id == elsewhere.id
        own = _project(organization, elsewhere, "Media Elsewhere Project")
        own_media = _media(own)
        media = _media(project)
        with patch(SIGN, return_value=SIGNED) as sign:
            refused = key.client.get(_url(project, media.id))
            allowed = key.client.get(_url(own, own_media.id))
        # The project of the default workspace is out of the key's scope.
        assert refused.status_code == status.HTTP_404_NOT_FOUND, refused.content
        assert "Project not found." in str(refused.json())
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert sign.call_count == 1

    def test_cross_org_project_is_404(self, key_client, user, project):
        other_org = Organization.objects.create(name="Other Org")
        other_ws = Workspace.no_workspace_objects.create(
            name="Other WS",
            organization=other_org,
            created_by=user,
            is_default=True,
            is_active=True,
        )
        foreign = _project(other_org, other_ws, "Foreign")
        media = _media(foreign)
        with patch(SIGN) as sign:
            response = key_client.get(_url(foreign, media.id))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        # Refused at the project, before any media lookup.
        assert "Project not found." in str(response.json())
        sign.assert_not_called()

    def test_media_of_another_project_in_the_org_is_404(
        self, key_client, organization, workspace, project
    ):
        sibling = _project(organization, workspace, "Sibling")
        media = _media(sibling)
        with patch(SIGN) as sign:
            response = key_client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert NOT_FOUND in str(response.json())
        sign.assert_not_called()

    def test_unknown_id_is_404_like_another_projects_item(
        self, key_client, organization, workspace, project
    ):
        sibling = _project(organization, workspace, "Sibling")
        elsewhere = _media(sibling)
        with patch(SIGN):
            missing = key_client.get(_url(project, uuid.uuid4()))
            hidden = key_client.get(_url(project, elsewhere.id))
        assert missing.status_code == status.HTTP_404_NOT_FOUND
        assert hidden.status_code == status.HTTP_404_NOT_FOUND
        assert missing.json() == hidden.json()
        assert NOT_FOUND in str(missing.json())

    def test_deleted_media_is_404(self, key_client, project):
        media = _media(project)
        ObserveMedia.no_workspace_objects.filter(id=media.id).update(deleted=True)
        with patch(SIGN) as sign:
            response = key_client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert NOT_FOUND in str(response.json())
        sign.assert_not_called()

    def test_pii_redacting_project_serves_no_media(self, key_client, project):
        media = _media(project)
        project.metadata = {"pii_redaction_enabled": True}
        project.save()
        with patch(SIGN) as sign:
            response = key_client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert NOT_FOUND in str(response.json())
        sign.assert_not_called()

    def test_request_without_a_key_is_refused(self, api_client, project):
        media = _media(project)
        response = api_client.get(_url(project, media.id))
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


class TestSigningFailure:
    @pytest.mark.parametrize("error", [RuntimeError(BUCKET), OSError(STORAGE_KEY)])
    def test_signer_failure_is_a_fixed_503(self, key_client, project, error):
        media = _media(project)
        with capture_logs() as logs, patch(SIGN, side_effect=error):
            response = key_client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        # Only the error class is logged: no provider message, key or bucket.
        logged = str(logs)
        assert "public_media_sign_failed" in logged
        assert BUCKET not in logged
        assert STORAGE_KEY not in logged
        text = response.content.decode()
        assert UNAVAILABLE in text
        assert BUCKET not in text
        assert STORAGE_KEY not in text
        assert "Traceback" not in text


class TestNoStorageDetails:
    def test_the_signed_url_is_never_logged(self, key_client, project):
        media = _media(project)
        with capture_logs() as logs, patch(SIGN, return_value=SIGNED):
            response = key_client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_200_OK, response.content
        logged = str(logs)
        assert SIGNED not in logged
        assert STORAGE_KEY not in logged

    def test_response_has_only_the_signed_url_as_storage_detail(
        self, key_client, project
    ):
        media = _media(project)
        with patch(SIGN, return_value=SIGNED):
            response = key_client.get(_url(project, media.id))
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert set(body) == {
            "id",
            "content_type",
            "size_bytes",
            "created_at",
            "download_url",
            "expires_at",
        }
        text = response.content.decode()
        assert STORAGE_KEY not in text
        assert "storage_key" not in text
        assert media.sha256 not in text
        assert str(project.organization_id) not in text
