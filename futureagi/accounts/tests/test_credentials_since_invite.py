"""Review and revoke of what an account made after an invite-link password.

All data is synthetic: example.com addresses and generated keys and tokens.
"""

import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import call

import pytest
from django.core import mail
from django.core.cache import cache
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.authentication import (
    APIKeyAuthentication,
    generate_encrypted_message,
)
from accounts.invite_tokens import invite_token_generator
from accounts.models.auth_token import (
    PASSWORD_RESET_ORIGIN,
    PASSWORD_RESET_PURPOSE,
    AuthToken,
    AuthTokenType,
)
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.credentials_since_invite import (
    INVITE_PASSWORD_SET_AT,
    PASSWORD_RESET_AT,
    revoke_credential,
    send_password_changed_notice,
)
from accounts.views.credentials_since_invite import (
    CredentialRevokeAllView,
    CredentialRevokeView,
    CredentialsSinceInviteView,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

LIST_URL = "/accounts/credentials-since-invite/"
# Named apart from connections made from MCP apps, which are never listed.
OLDER_MCP_LABEL = "MCP access token (older connection)"
REVOKE_URL = "/accounts/credentials-since-invite/revoke/"
REVOKE_ALL_URL = "/accounts/credentials-since-invite/revoke-all/"
NEW_PASSWORD = "Synthetic-Pass-7314!"


def _mark_invite_password(account, when):
    account.update_config(**{INVITE_PASSWORD_SET_AT: when.isoformat()})


def _key(account, name, *, key_type="user", minted=False, created_at=None):
    owner = {"minted_by": account} if minted else {"user": account}
    extra = {}
    if key_type == "coding_agent":
        extra["simulation_environment_id"] = uuid.uuid4()
    key = OrgApiKey.no_workspace_objects.create(
        organization=account.organization,
        name=name,
        type=key_type,
        **owner,
        **extra,
    )
    if created_at is not None:
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(created_at=created_at)
        key.refresh_from_db()
    return key


def _grant(account, workspace, *, client_id, created_at=None):
    from mcp_server.models.connection import MCPConnection
    from mcp_server.oauth_utils import generate_oauth_token, generate_refresh_token

    session_hash = account.get_session_auth_hash()
    access, expires_at = generate_oauth_token(
        user_id=account.id,
        org_id=account.organization_id,
        workspace_id=workspace.id if workspace else None,
        client_id=client_id,
        scope=["evaluations"],
        session_hash=session_hash,
    )
    refresh = generate_refresh_token(
        user_id=account.id,
        org_id=account.organization_id,
        client_id=client_id,
        scope=["evaluations"],
        session_hash=session_hash,
    )
    if workspace is None:
        # Otherwise save() fills in the request's workspace.
        clear_workspace_context()
    grant = MCPConnection.no_workspace_objects.create(
        user=account,
        organization=account.organization,
        workspace=workspace,
        # As the older token endpoint writes it: no client name.
        oauth_token_encrypted=access,
        oauth_refresh_token_encrypted=refresh,
        oauth_token_expires_at=expires_at,
    )
    if created_at is not None:
        MCPConnection.no_workspace_objects.filter(pk=grant.pk).update(
            created_at=created_at
        )
        grant.refresh_from_db()
    return grant


def _oauth_client(client_id, secret):
    from mcp_server.models.oauth_client import MCPOAuthClient
    from mcp_server.oauth_utils import hash_client_secret

    return MCPOAuthClient.objects.create(
        client_id=client_id,
        client_secret_hash=hash_client_secret(secret),
        name=f"Client {client_id}",
        redirect_uris=["https://example.com/callback"],
    )


def _refresh(refresh_token, client_id, secret):
    return APIClient().post(
        "/mcp/oauth/token/",
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": secret,
        },
        format="json",
        REMOTE_ADDR="198.51.100.21",
    )


def _bearer_works(token) -> bool:
    from mcp_server.mcp_app import _authenticate_via_oauth

    try:
        return _authenticate_via_oauth(token) is not None
    finally:
        clear_workspace_context()


def _key_authenticates(key) -> bool:
    clear_workspace_context()
    request = Request(
        APIRequestFactory().get(
            "/accounts/user-info/",
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
        )
    )
    try:
        return APIKeyAuthentication().authenticate(request) is not None
    except AuthenticationFailed:
        return False
    finally:
        clear_workspace_context()


@pytest.fixture
def other_user(db, organization, workspace):
    account = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        password="Other-Synthetic-9182!",
        name="Other Person",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=account,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        workspace=workspace,
        user=account,
        defaults={
            "organization_membership": org_membership,
            "role": Level.to_ws_role(Level.MEMBER),
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    return account


@pytest.fixture
def since():
    return timezone.now() - timedelta(hours=1)


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.mark.django_db
class TestListing:
    def test_nothing_without_an_invite_link_password(self, auth_client, user):
        _key(user, "Synthetic key")

        response = auth_client.get(LIST_URL)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data == {
            "since": None,
            "mailbox_confirmed": False,
            "items": [],
        }

    def test_only_own_items_made_since(
        self, auth_client, user, other_user, workspace, since
    ):
        _mark_invite_password(user, since)
        older = since - timedelta(days=1)
        own_key = _key(user, "Own key")
        own_mcp_key = _key(user, "Own MCP key", key_type="mcp")
        agent_key = _key(user, "Agent key", key_type="coding_agent", minted=True)
        own_grant = _grant(user, workspace, client_id="own-client")
        _key(user, "Older key", created_at=older)
        _grant(user, None, client_id="older-client", created_at=older)
        disabled = _key(user, "Disabled key")
        OrgApiKey.no_workspace_objects.filter(pk=disabled.pk).update(enabled=False)
        _key(other_user, "Someone else's key")
        _grant(other_user, None, client_id="other-client")
        system_keys = OrgApiKey.no_workspace_objects.filter(
            organization=user.organization, type="system"
        )
        if not system_keys.exists():
            OrgApiKey.no_workspace_objects.create(
                organization=user.organization, type="system"
            )

        response = auth_client.get(LIST_URL)

        assert response.status_code == status.HTTP_200_OK, response.content
        listed = {(item["kind"], item["id"]) for item in response.data["items"]}
        assert listed == {
            ("api_key", str(own_key.id)),
            ("api_key", str(own_mcp_key.id)),
            ("api_key", str(agent_key.id)),
            ("api_key", str(disabled.id)),
            ("mcp_grant", str(own_grant.id)),
        }
        assert response.data["mailbox_confirmed"] is False
        for item in response.data["items"]:
            assert set(item) == {"id", "kind", "name", "label", "created_at"}
        items = {item["id"]: item for item in response.data["items"]}
        # A key disabled before the review is listed, with its state.
        assert items[str(disabled.id)]["label"] == "API key (disabled)"
        assert items[str(own_key.id)]["label"] == "API key"
        assert items[str(own_grant.id)]["label"] == OLDER_MCP_LABEL
        # Named by what the older endpoint records: time added and workspace.
        grant_name = items[str(own_grant.id)]["name"]
        assert grant_name.startswith("MCP access token, added ")
        assert grant_name.endswith(f", workspace {workspace.name}")

    def test_mailbox_confirmed_after_a_later_reset(self, auth_client, user, since):
        _mark_invite_password(user, since)
        user.update_config(**{PASSWORD_RESET_AT: timezone.now().isoformat()})

        response = auth_client.get(LIST_URL)

        assert response.data["mailbox_confirmed"] is True

    def test_never_returns_a_key_or_token(self, auth_client, user, workspace, since):
        _mark_invite_password(user, since)
        key = _key(user, "Own key")
        grant = _grant(user, workspace, client_id="own-client")

        body = auth_client.get(LIST_URL).content.decode()

        for secret in (
            key.api_key,
            key.secret_key,
            grant.oauth_token_encrypted,
            grant.oauth_refresh_token_encrypted,
        ):
            assert secret not in body

    def test_an_api_key_cannot_read_it(self, user, since):
        _mark_invite_password(user, since)
        key = _key(user, "Own key")

        response = APIClient().get(
            LIST_URL, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "Own key" not in response.content.decode()


@pytest.mark.django_db
class TestRevokeOne:
    def test_revokes_own_key_and_it_stops_working(self, auth_client, user, since):
        _mark_invite_password(user, since)
        key = _key(user, "Own key")
        assert _key_authenticates(key)

        response = auth_client.post(
            REVOKE_URL, {"kind": "api_key", "id": str(key.id)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data == {"revoked": 1}
        key.refresh_from_db()
        assert key.enabled is False
        assert key.deleted is False
        assert not _key_authenticates(key)

    def test_revoking_a_key_evicts_it_from_collector_caches_after_commit(
        self, user, since, mocker, django_capture_on_commit_callbacks
    ):
        _mark_invite_password(user, since)
        key = _key(user, "Own key")
        evict = call(key.api_key, key.secret_key)
        # Patched after the key is made: only callbacks registered inside the
        # block below run, so the eviction its creation queued cannot count.
        publish = mocker.patch("accounts.key_cache.publish_key_revocation")

        with django_capture_on_commit_callbacks(execute=True):
            # The service the revoke views call; their HTTP path is covered
            # above. Calling it keeps only this save's callbacks in play.
            revoked = revoke_credential(user, "api_key", key.id)
            # Not before commit: a collector could refill from the old row.
            assert evict not in publish.call_args_list

        assert revoked is True
        assert evict in publish.call_args_list
        key.refresh_from_db()
        assert key.enabled is False

    def test_revoking_a_key_already_disabled_keeps_it_disabled_and_evicts_it(
        self, auth_client, user, since, mocker, django_capture_on_commit_callbacks
    ):
        _mark_invite_password(user, since)
        key = _key(user, "Disabled key")
        # Disabled before the review, as the keys page can do.
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(enabled=False)
        (item,) = auth_client.get(LIST_URL).data["items"]
        assert (item["id"], item["label"]) == (str(key.id), "API key (disabled)")

        response = auth_client.post(
            REVOKE_URL, {"kind": "api_key", "id": str(key.id)}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data == {"revoked": 1}

        publish = mocker.patch("accounts.key_cache.publish_key_revocation")
        with django_capture_on_commit_callbacks(execute=True):
            revoked = revoke_credential(user, "api_key", key.id)

        assert revoked is True
        assert call(key.api_key, key.secret_key) in publish.call_args_list
        key.refresh_from_db()
        assert key.enabled is False
        assert not _key_authenticates(key)

    def test_refuses_another_users_key(self, auth_client, user, other_user, since):
        _mark_invite_password(user, since)
        _mark_invite_password(other_user, since)
        theirs = _key(other_user, "Someone else's key")

        response = auth_client.post(
            REVOKE_URL, {"kind": "api_key", "id": str(theirs.id)}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        theirs.refresh_from_db()
        assert theirs.enabled is True

    def test_refuses_a_key_made_before(self, auth_client, user, since):
        _mark_invite_password(user, since)
        older = _key(user, "Older key", created_at=since - timedelta(days=1))

        response = auth_client.post(
            REVOKE_URL, {"kind": "api_key", "id": str(older.id)}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        older.refresh_from_db()
        assert older.enabled is True

    def test_refuses_everything_without_an_invite_link_password(
        self, auth_client, user
    ):
        key = _key(user, "Own key")

        response = auth_client.post(
            REVOKE_URL, {"kind": "api_key", "id": str(key.id)}, format="json"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        key.refresh_from_db()
        assert key.enabled is True

    def test_revokes_own_grant_for_bearer_and_refresh(
        self, auth_client, user, other_user, workspace, since
    ):
        _mark_invite_password(user, since)
        _oauth_client("own-client", "own-secret")
        _oauth_client("other-client", "other-secret")
        grant = _grant(user, workspace, client_id="own-client")
        control = _grant(other_user, workspace, client_id="other-client")
        access = grant.oauth_token_encrypted
        refresh = grant.oauth_refresh_token_encrypted
        assert _bearer_works(access)

        response = auth_client.post(
            REVOKE_URL, {"kind": "mcp_grant", "id": str(grant.id)}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert not _bearer_works(access)
        refused = _refresh(refresh, "own-client", "own-secret")
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert refused.json()["error"] == "invalid_grant"
        grant.refresh_from_db()
        assert grant.oauth_token_encrypted is None
        assert grant.oauth_refresh_token_encrypted is None
        # The same request for an untouched grant still works.
        renewed = _refresh(
            control.oauth_refresh_token_encrypted, "other-client", "other-secret"
        )
        assert renewed.status_code == status.HTTP_200_OK, renewed.content


@pytest.mark.django_db
class TestRevokeAll:
    def test_revokes_every_listed_item_only(
        self, auth_client, user, other_user, workspace, since
    ):
        _mark_invite_password(user, since)
        keys = [
            _key(user, "Own key"),
            _key(user, "Agent key", key_type="coding_agent", minted=True),
        ]
        grant = _grant(user, workspace, client_id="own-client")
        access = grant.oauth_token_encrypted
        older = _key(user, "Older key", created_at=since - timedelta(days=1))
        theirs = _key(other_user, "Someone else's key")

        response = auth_client.post(REVOKE_ALL_URL, {}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.data == {"revoked": 3}
        for key in keys:
            key.refresh_from_db()
            assert key.enabled is False
        assert not _bearer_works(access)
        older.refresh_from_db()
        theirs.refresh_from_db()
        assert older.enabled is True
        assert theirs.enabled is True
        # Revoked keys stay listed as disabled; the revoked grant is gone.
        remaining = auth_client.get(LIST_URL).data["items"]
        assert {item["id"] for item in remaining} == {str(key.id) for key in keys}
        assert all(item["label"].endswith(" (disabled)") for item in remaining)

    def test_nothing_without_an_invite_link_password(self, auth_client, user):
        key = _key(user, "Own key")

        response = auth_client.post(REVOKE_ALL_URL, {}, format="json")

        assert response.data == {"revoked": 0}
        key.refresh_from_db()
        assert key.enabled is True


@pytest.mark.django_db
class TestSessionScopedToOneOrganization:
    """The listing and revokes span every organization the account is in, so a
    session signed in through one organization's SAML is refused."""

    @pytest.mark.parametrize("action", ["list", "revoke", "revoke_all"])
    def test_is_refused_and_changes_nothing(self, user, since, action):
        _mark_invite_password(user, since)
        key = _key(user, "Own key")
        factory = APIRequestFactory()
        if action == "list":
            view, request = CredentialsSinceInviteView, factory.get(LIST_URL)
        elif action == "revoke":
            view = CredentialRevokeView
            request = factory.post(
                REVOKE_URL, {"kind": "api_key", "id": str(key.id)}, format="json"
            )
        else:
            view = CredentialRevokeAllView
            request = factory.post(REVOKE_ALL_URL, {}, format="json")
        request.auth_scope = SimpleNamespace(org_id=user.organization_id)
        force_authenticate(request, user=user)

        response = view.as_view()(request)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "saml_scoped_session" in str(response.data)
        assert "Own key" not in str(response.data)
        key.refresh_from_db()
        assert key.enabled is True


@pytest.mark.django_db
class TestInviteLinkRecordsTheTime:
    def test_accepting_an_invite_link_records_it(self, user, organization):
        invitee = User.objects.create_user(
            email=f"invitee-{uuid.uuid4().hex[:8]}@example.com",
            password=None,
            name="Invitee",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
            invited_by=user,
            is_active=False,
        )
        invite = OrganizationInvite.objects.create(
            organization=organization,
            target_email=invitee.email,
            level=Level.MEMBER,
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        uid = urlsafe_base64_encode(force_bytes(invitee.pk))
        token = f"offer-{invite_token_generator.for_offer(invite).make_token(invitee)}"
        before = timezone.now()

        response = APIClient().post(
            f"/accounts/accept-invitation/{uid}/{token}/",
            {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        invitee.refresh_from_db()
        recorded = invitee.config.get(INVITE_PASSWORD_SET_AT)
        assert recorded is not None
        assert datetime.fromisoformat(recorded) >= before


def _reset_link(account):
    row = AuthToken.objects.create(
        user=account,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        auth_origin=PASSWORD_RESET_ORIGIN,
    )
    token = generate_encrypted_message(
        {
            "user_id": str(account.id),
            "id": str(row.id),
            "purpose": PASSWORD_RESET_PURPOSE,
        }
    )
    uid = urlsafe_base64_encode(force_bytes(account.pk))
    return f"/accounts/password-reset-confirm/{uid}/{token}/"


@pytest.mark.django_db
class TestPasswordChangedEmail:
    def test_reset_lists_names_and_times_never_secrets(
        self, api_client, user, workspace, since
    ):
        _mark_invite_password(user, since)
        key = _key(user, "Synthetic deploy key")
        grant = _grant(user, workspace, client_id="own-client")
        mail.outbox = []

        response = api_client.post(
            _reset_link(user),
            {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        user.refresh_from_db()
        assert user.config.get(PASSWORD_RESET_AT)
        (message,) = mail.outbox
        assert message.to == [user.email]
        html = message.alternatives[0][0]
        for text in (message.body, html):
            assert "Synthetic deploy key" in text
            assert f"workspace {workspace.name}" in text
            for secret in (
                key.api_key,
                key.secret_key,
                grant.oauth_token_encrypted,
                grant.oauth_refresh_token_encrypted,
            ):
                assert secret not in text
        assert "/dashboard/settings/profile-settings" in html
        # The older tokens are named apart from MCP app connections, which the
        # email says are not listed.
        assert OLDER_MCP_LABEL in html
        assert "Connections made from MCP apps" in html
        assert "MCP app access" not in html

    def test_no_email_without_an_invite_link_password(self, api_client, user):
        _key(user, "Synthetic deploy key")
        mail.outbox = []

        response = api_client.post(
            _reset_link(user),
            {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert mail.outbox == []

    def test_no_email_when_nothing_was_made(self, user, since):
        _mark_invite_password(user, since)
        mail.outbox = []

        send_password_changed_notice(user)

        assert mail.outbox == []

    def test_a_failed_send_never_fails_the_reset(
        self, api_client, user, since, monkeypatch
    ):
        _mark_invite_password(user, since)
        _key(user, "Synthetic deploy key")

        def refuse(*args, **kwargs):
            raise RuntimeError("synthetic mail outage")

        monkeypatch.setattr("tfc.utils.email.email_helper", refuse)

        response = api_client.post(
            _reset_link(user),
            {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
