"""Callers below organization Admin inviting addresses that are not active
members of the organization, on every entry point:

- POST /accounts/workspaces/<workspace_id>/members/
- POST /accounts/workspace/invite/
- POST /accounts/organization/invite/

Every such address takes one path, whoever holds it: one pending invite and
one queued delivery task, with the same answer. The request writes no account,
membership or legacy organization link and sends no email; memberships come
only from accepting the invite, at the invite's level.
"""

import importlib
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
import pytest
from django.apps import apps as django_apps
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.models.query import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status

import accounts.services.address_invite as address_invite
from accounts.authentication import APIKeyAuthentication, generate_encrypted_message
from accounts.models.auth_token import (
    AUTH_ORIGIN_INVITE_LINK,
    AUTH_ORIGIN_PASSKEY,
    AUTH_ORIGIN_PASSKEY_UNPROVEN,
    AUTH_ORIGIN_PASSWORD,
    AUTH_ORIGIN_PASSWORD_2FA,
    PASSWORD_RESET_ORIGIN,
    PASSWORD_RESET_PURPOSE,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.models.organization import Organization
from accounts.models.organization_invite import (
    READMIT_REFUSED_MESSAGE,
    RESEND_REFUSED_MESSAGE,
    InviteReadmitRefused,
    InviteStatus,
    OrganizationInvite,
)
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.recovery_code import RecoveryCode
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import User
from accounts.models.webauthn_credential import WebAuthnCredential
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.invite_grants import InviteGrantRefused
from accounts.services.token_service import accept_pending_invites, issue_tokens
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.utils import (
    INVITED_TO_ORGANIZATION_KEY,
    build_invite_links,
    invite_accept_token_matches,
    make_invite_accept_token,
    refresh_pending_invite_expiration,
    send_invite_email,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tfc.utils.error_codes import get_error_message

CLASSES = (
    "no_account",
    "active_elsewhere",
    "inactive_elsewhere",
    "deactivated_elsewhere",
    "former_member_here",
    "deactivated_here",
    "never_activated_here",
)
ENDPOINTS = ("workspace_members", "workspace_invite", "organization_invite")

NEW_PASSWORD = "Fresh-Pass-4821!"
ACCEPT_BODY = {"new_password": NEW_PASSWORD, "repeat_password": NEW_PASSWORD}

# Volatile per-row values: ids and timestamps differ for every address.
_VOLATILE_KEYS = {
    "id",
    "user_id",
    "created_at",
    "joined_at",
    "start_date",
    "last_updated_date",
    "workspace_member_since",
}

_EMAIL_MODULES = (
    "accounts.services.address_invite",
    "accounts.utils",
    "accounts.views.workspace",
    "accounts.views.workspace_management",
)


def _address(case):
    # One local part for every case, so names built from the address match.
    return f"casey.invitee@{case.replace('_', '-')}.example.com"


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture(autouse=True)
def sent_emails(monkeypatch):
    sent = []
    for module in _EMAIL_MODULES:
        monkeypatch.setattr(
            f"{module}.email_helper", lambda *args, **kwargs: sent.append(args)
        )
    return sent


@pytest.fixture(autouse=True)
def _not_oss(monkeypatch):
    # Invite links are listed only on OSS deployments.
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)


def _idp_sign_in(account):
    """The sign-in accept as an identity provider's sign-in runs it: one
    that asserted, for the request, that the account's address is verified
    (a Google sign-in; ``sign_in_proves_mailbox``). A password sign-in
    passes no such address and accepts nothing."""
    accept_pending_invites(account, idp_verified_email=account.email)


@pytest.fixture
def ws_admin(db, organization, workspace):
    """Organization Member who is Workspace Admin of ``workspace``."""
    set_workspace_context(workspace=workspace)
    caller = User.objects.create_user(
        email="ws-admin@futureagi.com",
        password="wsadminpassword123",
        name="Workspace Admin",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=caller,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=caller,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_row,
        is_active=True,
    )
    return caller


@pytest.fixture
def ws_admin_client(api_client, ws_admin, workspace):
    api_client.force_authenticate(user=ws_admin)
    api_client.set_workspace(workspace)
    return api_client


@pytest.fixture
def org_admin(db, organization, workspace):
    """Organization Admin, and Workspace Admin of ``workspace``."""
    admin = User.objects.create_user(
        email="org-admin@futureagi.com",
        password="orgadminpassword123",
        name="Org Admin",
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=admin,
        organization=organization,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=admin,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        organization_membership=org_row,
        is_active=True,
    )
    return admin


@pytest.fixture
def org_admin_client(org_admin, workspace):
    # The root conftest tears down every client of this class after the test.
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=org_admin)
    client.set_workspace(workspace)
    return client


@pytest.fixture
def other_org(db):
    return Organization.objects.create(name="Elsewhere Org")


@pytest.fixture
def other_owner(other_org):
    owner = User.objects.create_user(
        email="elsewhere-owner@example.com",
        password="elsewherepassword123",
        name="Elsewhere Owner",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=other_org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    return owner


@pytest.fixture
def other_workspace(other_org, other_owner):
    return Workspace.objects.create(
        name="Elsewhere Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_owner,
    )


@pytest.fixture
def make_account(
    user, organization, workspace, other_org, other_workspace, other_owner
):
    def make(case):
        return _account_for(
            case, user, organization, workspace, other_org, other_workspace, other_owner
        )

    return make


def _account_for(
    case, owner, organization, workspace, other_org, other_workspace, other_owner
):
    """The account at the case's address, in the state the case names."""
    address = _address(case)
    if case == "no_account":
        return None
    if case.endswith("_elsewhere"):
        pending = case == "inactive_elsewhere"
        account = User.objects.create_user(
            email=address,
            password="elsewherepassword123",
            name="Elsewhere Name",
            organization=other_org,
            organization_role=OrganizationRoles.MEMBER,
            invited_by=other_owner,
            is_active=not pending,
        )
        org_row = OrganizationMembership.no_workspace_objects.create(
            user=account,
            organization=other_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            invited_by=other_owner,
            is_active=not pending,
        )
        WorkspaceMembership._base_manager.create(
            workspace=other_workspace,
            user=account,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=org_row,
            is_active=not pending,
        )
        if case == "deactivated_elsewhere":
            account.deactivate_account(other_org.id)
    elif case == "never_activated_here":
        account = User.objects.create_user(
            email=address,
            password="pendingpassword123",
            name="Pending Here",
            organization=organization,
            organization_role=None,
            invited_by=owner,
            is_active=False,
        )
        OrganizationMembership.no_workspace_objects.create(
            user=account,
            organization=organization,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
            invited_by=owner,
            is_active=False,
        )
    else:
        # A former Admin of this organization, removed: the row here is
        # inactive at its old level and the legacy field still names it.
        account = User.objects.create_user(
            email=address,
            password="formerpassword123",
            name="Former Admin",
            organization=organization,
            organization_role=OrganizationRoles.ADMIN,
        )
        org_row = OrganizationMembership.no_workspace_objects.create(
            user=account,
            organization=organization,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=False,
        )
        WorkspaceMembership._base_manager.create(
            workspace=workspace,
            user=account,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=org_row,
            is_active=False,
        )
        if case == "deactivated_here":
            account.deactivate_account(organization.id)
    account.refresh_from_db()
    assert account.is_active is (case in ("active_elsewhere", "former_member_here"))
    assert account.is_deactivated is case.startswith("deactivated")
    return account


def _row_state(row, scope_id):
    # Strings, so rows with and without a level still sort.
    values = (scope_id, row.is_active, row.deleted, row.level, row.role)
    return tuple(str(value) for value in values)


def _account_state(account):
    """Everything about an account and its memberships, in any organization."""
    account.refresh_from_db()
    org_rows = OrganizationMembership._base_manager.filter(user=account)
    ws_rows = WorkspaceMembership._base_manager.filter(user=account)
    return {
        "is_active": account.is_active,
        "organization_id": account.organization_id,
        "organization_role": account.organization_role,
        "name": account.name,
        "password": account.password,
        "config": account.config,
        "deactivation_source": account.deactivation_source,
        "org_rows": sorted(_row_state(row, row.organization_id) for row in org_rows),
        "ws_rows": sorted(_row_state(row, row.workspace_id) for row in ws_rows),
    }


def _rows_snapshot():
    """Every account and membership row, to prove a request wrote none."""
    return (
        sorted(
            str((u.id, u.email, u.is_active, u.organization_id, u.password))
            for u in User.objects.all()
        ),
        sorted(
            _row_state(row, row.organization_id) + (str(row.user_id),)
            for row in OrganizationMembership._base_manager.all()
        ),
        sorted(
            _row_state(row, row.workspace_id) + (str(row.user_id),)
            for row in WorkspaceMembership._base_manager.all()
        ),
    )


def _post(
    client,
    endpoint,
    workspace,
    address,
    role=OrganizationRoles.WORKSPACE_MEMBER,
    org_level=Level.VIEWER,
    ws_level=Level.WORKSPACE_MEMBER,
):
    """One address, or a list of them as one batch."""
    addresses = address if isinstance(address, list) else [address]
    if endpoint == "workspace_members":
        return client.post(
            f"/accounts/workspaces/{workspace.id}/members/",
            {"users": [{"email": a, "role": role} for a in addresses]},
            format="json",
        )
    if endpoint == "workspace_invite":
        return client.post(
            "/accounts/workspace/invite/",
            {
                "emails": addresses,
                "role": role,
                "workspace_ids": [str(workspace.id)],
                "select_all": False,
            },
            format="json",
        )
    return client.post(
        "/accounts/organization/invite/",
        {
            "emails": addresses,
            "org_level": org_level,
            "workspace_access": [
                {"workspace_id": str(workspace.id), "level": ws_level}
            ],
        },
        format="json",
    )


def _normalised(value, address):
    """``value`` with the address replaced, so different addresses compare."""
    return json.loads(json.dumps(value, default=str).replace(address, "ADDRESS"))


def _rows_seen_by_caller(client, workspace, address):
    """The rows for ``address`` in every member list the caller can read."""
    legacy = client.get(f"/accounts/workspaces/{workspace.id}/members/")
    users = client.get("/accounts/user/list/", {"workspace_id": str(workspace.id)})
    members = client.get(f"/accounts/workspace/{workspace.id}/members/")
    assert legacy.status_code == status.HTTP_200_OK, legacy.json()
    assert users.status_code == status.HTTP_200_OK, users.json()
    assert members.status_code == status.HTTP_200_OK, members.json()

    def rows(listed):
        return [
            {key: value for key, value in row.items() if key not in _VOLATILE_KEYS}
            for row in listed
            if row["email"].lower() == address
        ]

    seen = {
        "workspace_members": rows(legacy.json()["result"]["members"]),
        "user_list": rows(users.json()["results"]),
        "member_list": rows(members.json()["result"]["results"]),
    }
    return _normalised(seen, address)


def _pending(organization, address):
    return OrganizationInvite.objects.get(
        organization=organization,
        target_email=address,
        status=InviteStatus.PENDING,
    )


def _accept_link(account, invite=None):
    """The accept-invitation API path for ``account``. With ``invite``, the
    token is bound to that invite, as every link minted for an account
    created for an invite is; without, it is the account's own token."""
    uidb64 = urlsafe_base64_encode(force_bytes(account.pk))
    if invite is not None:
        token = make_invite_accept_token(account, invite)
    else:
        token = default_token_generator.make_token(account)
    return f"/accounts/accept-invitation/{uidb64}/{token}/"


# =============================================================================
# One code path for every address class, on every entry point
# =============================================================================


def _patched_request_path():
    """The request path with the invite upsert and the enqueue replaced. The
    upsert reports a created invite, so the enqueue runs."""
    return (
        patch.object(
            address_invite, "upsert_pending_invite", return_value=(None, True)
        ),
        patch.object(address_invite, "enqueue_invite_delivery"),
    )


def _query_count(callable_):
    with CaptureQueriesContext(connection) as queries:
        response = callable_()
    return len(queries), response


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_every_address_class_takes_the_same_code_path(
    endpoint,
    ws_admin_client,
    workspace,
    make_account,
    sent_emails,
    django_assert_num_queries,
):
    for case in CLASSES:
        make_account(case)
    before = _rows_snapshot()
    upsert_patch, enqueue_patch = _patched_request_path()
    with upsert_patch, enqueue_patch:
        # Warm-up, so per-process caches do not count against one class.
        _post(ws_admin_client, endpoint, workspace, _address("warm_up"))
        queries, _ = _query_count(
            lambda: _post(ws_admin_client, endpoint, workspace, _address("fresh"))
        )

    observed = {}
    for case in CLASSES:
        address = _address(case)
        upsert_patch, enqueue_patch = _patched_request_path()
        with (
            upsert_patch as upsert,
            enqueue_patch as enqueue,
            patch.object(User, "set_password") as set_password,
            patch.object(default_token_generator, "make_token") as make_token,
            django_assert_num_queries(queries),
        ):
            response = _post(ws_admin_client, endpoint, workspace, address)
        assert not set_password.called, case
        assert not make_token.called, case
        observed[case] = {
            "status": response.status_code,
            "body": _normalised(response.json(), address),
            "upsert": [_normalised(c.kwargs, address) for c in upsert.call_args_list],
            "enqueue": [_normalised(c.kwargs, address) for c in enqueue.call_args_list],
        }

    expected = observed["no_account"]
    for case in CLASSES:
        assert observed[case] == expected, case
    assert expected["status"] in (status.HTTP_200_OK, status.HTTP_201_CREATED)
    assert len(expected["upsert"]) == 1
    assert len(expected["enqueue"]) == 1
    assert expected["upsert"][0]["email"] == "ADDRESS"
    # No account, membership or email on the request path, for any class.
    assert _rows_snapshot() == before
    assert sent_emails == []


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_mixed_batch_runs_the_same_queries_as_a_fresh_one(
    endpoint, ws_admin_client, workspace, make_account, django_assert_num_queries
):
    """The batch is classified with one query of the same shape: a batch of
    every class costs what a batch of new addresses of the same size costs."""
    for case in CLASSES:
        make_account(case)
    mixed = [_address(case) for case in CLASSES]
    fresh = [_address(f"fresh_{index}") for index in range(len(CLASSES))]
    upsert_patch, enqueue_patch = _patched_request_path()
    with upsert_patch, enqueue_patch:
        _post(ws_admin_client, endpoint, workspace, _address("warm_up"))
        queries, response = _query_count(
            lambda: _post(ws_admin_client, endpoint, workspace, fresh)
        )
        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
        with django_assert_num_queries(queries):
            response = _post(ws_admin_client, endpoint, workspace, mixed)
    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_repeated_address_is_invited_once(
    endpoint, ws_admin_client, organization, workspace
):
    variants = [
        " Casey.Invitee@Repeat.Example.com ",
        "casey.invitee@repeat.example.com",
    ]
    batch = [variants[index % 2] for index in range(50)]

    with patch.object(
        address_invite,
        "enqueue_invite_delivery",
        wraps=address_invite.enqueue_invite_delivery,
    ) as enqueue:
        response = _post(ws_admin_client, endpoint, workspace, batch)

    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
    assert enqueue.call_count == 1
    assert (
        OrganizationInvite.objects.filter(
            organization=organization,
            target_email__iexact="casey.invitee@repeat.example.com",
        ).count()
        == 1
    )


RESEND_URL = "/accounts/organization/invite/resend/"


@pytest.mark.integration
@pytest.mark.api
def test_resend_takes_the_same_code_path_for_every_class(
    user, ws_admin_client, organization, workspace, make_account, sent_emails
):
    # Below org Admin only an invite an org Admin or Owner sent is resent
    # (``resend_refused``).
    invites = {}
    for case in CLASSES:
        make_account(case)
        invites[case] = OrganizationInvite.objects.create(
            organization=organization,
            target_email=_address(case),
            level=Level.VIEWER,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
            invited_by=user,
            sent_by_org_admin=True,
        )
    before = _rows_snapshot()

    observed = {}
    for case in CLASSES:
        address = _address(case)
        with (
            patch.object(address_invite, "enqueue_invite_delivery") as enqueue,
            patch.object(User, "set_password") as set_password,
            patch.object(default_token_generator, "make_token") as make_token,
        ):
            response = ws_admin_client.post(
                RESEND_URL, {"invite_id": str(invites[case].id)}, format="json"
            )
        assert not set_password.called, case
        assert not make_token.called, case
        observed[case] = {
            "status": response.status_code,
            "body": _normalised(response.json(), address),
            "enqueue": [_normalised(c.kwargs, address) for c in enqueue.call_args_list],
        }

    expected = observed["no_account"]
    for case in CLASSES:
        assert observed[case] == expected, case
    assert expected["status"] == status.HTTP_200_OK
    assert len(expected["enqueue"]) == 1
    assert expected["enqueue"][0]["email"] == "ADDRESS"
    assert expected["enqueue"][0]["workspace_id"] == str(workspace.id)
    # No account, membership or email on the request path, for any class.
    assert _rows_snapshot() == before
    assert sent_emails == []


@pytest.mark.integration
@pytest.mark.api
def test_workspace_admin_resend_cannot_change_the_invite_level(
    ws_admin, ws_admin_client, organization, workspace
):
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=_address("no_account"),
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=ws_admin,
    )
    invite.refresh_from_db()
    stamped = invite.created_at

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = ws_admin_client.post(
            RESEND_URL,
            {"invite_id": str(invite.id), "org_level": Level.MEMBER},
            format="json",
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert not enqueue.called
    invite.refresh_from_db()
    assert invite.level == Level.VIEWER
    assert invite.created_at == stamped


@pytest.mark.integration
@pytest.mark.api
def test_members_answer_names_the_level_stored(ws_admin_client, workspace):
    with patch.object(address_invite, "enqueue_invite_delivery"):
        response = _post(
            ws_admin_client,
            "workspace_members",
            workspace,
            _address("no_account"),
            role=OrganizationRoles.WORKSPACE_VIEWER,
        )

    assert response.status_code == status.HTTP_201_CREATED, response.json()
    [row] = response.json()["result"]["added_users"]
    assert row["action"] == "invited"
    assert row["role"] == OrganizationRoles.WORKSPACE_VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_owner_resend_still_sends_on_the_request(
    auth_client, user, organization, workspace, make_account, sent_emails
):
    account = make_account("active_elsewhere")
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=account.email,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=user,
    )

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = auth_client.post(
            RESEND_URL, {"invite_id": str(invite.id)}, format="json"
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert not enqueue.called
    # A password sign-in accepts nothing, so an active account is sent the
    # link bound to the invite.
    assert [args[1] for args in sent_emails] == ["invite_user.html"]


@pytest.mark.integration
@pytest.mark.api
def test_two_step_answers_and_lists_match(ws_admin_client, workspace, make_account):
    """organization/invite first, then the workspace endpoints: a fresh
    address and one active elsewhere get the same answers and lists."""
    make_account("active_elsewhere")
    observed = {}
    with patch.object(address_invite, "enqueue_invite_delivery"):
        for case in ("no_account", "active_elsewhere"):
            address = _address(case)
            responses = [
                _post(ws_admin_client, endpoint, workspace, address)
                for endpoint in (
                    "organization_invite",
                    "workspace_invite",
                    "workspace_members",
                )
            ]
            observed[case] = {
                "answers": [
                    (r.status_code, _normalised(r.json(), address)) for r in responses
                ],
                "lists": _rows_seen_by_caller(ws_admin_client, workspace, address),
            }

    assert observed["no_account"] == observed["active_elsewhere"]
    lists = observed["no_account"]["lists"]
    assert lists["workspace_members"] == []
    assert lists["user_list"] == []
    [invite_row] = lists["member_list"]
    assert invite_row["type"] == "invite"
    assert invite_row["org_level"] == Level.VIEWER
    assert "invite_link" not in invite_row


@pytest.mark.integration
@pytest.mark.api
def test_falcon_user_tools_show_no_change_before_accept(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    make_account,
    django_capture_on_commit_callbacks,
):
    import ai_tools.tools  # noqa: F401
    from ai_tools.base import ToolContext
    from ai_tools.registry import registry

    set_workspace_context(workspace=workspace, organization=organization, user=ws_admin)
    context = ToolContext(user=ws_admin, organization=organization, workspace=workspace)

    def seen():
        return {
            name: registry.get(name).run({}, context).data
            for name in ("list_users", "list_org_members", "get_organization")
        }

    make_account("active_elsewhere")
    before = seen()
    with patch("tfc.temporal.drop_in.start_activity") as start:
        for case in ("no_account", "active_elsewhere"):
            with django_capture_on_commit_callbacks(execute=True):
                response = _post(
                    ws_admin_client, "workspace_invite", workspace, _address(case)
                )
            assert response.status_code == status.HTTP_200_OK, response.json()
    assert start.call_count == 2
    # Run the queued deliveries, as the worker would.
    for call in start.call_args_list:
        address_invite.deliver_address_invite(*call.kwargs["args"])

    set_workspace_context(workspace=workspace, organization=organization, user=ws_admin)
    assert seen() == before
    created = User.objects.get(email=_address("no_account"))
    assert created.organization_id is None


# =============================================================================
# The delivery task
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_delivery_is_queued_after_commit(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    django_capture_on_commit_callbacks,
):
    address = _address("no_account")
    with patch("tfc.temporal.drop_in.start_activity") as start:
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            response = _post(ws_admin_client, "workspace_invite", workspace, address)
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert not start.called
        for callback in callbacks:
            callback()

    start.assert_called_once()
    assert start.call_args.args[0] == address_invite.DELIVERY_ACTIVITY
    assert start.call_args.kwargs["args"] == (
        str(organization.id),
        address,
        str(ws_admin.id),
        str(workspace.id),
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("case", CLASSES)
def test_delivery_task_sends_by_class(
    case, ws_admin, organization, workspace, make_account, sent_emails
):
    account = make_account(case)
    address = _address(case)
    before = _account_state(account) if account else None
    OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=ws_admin,
    )

    address_invite.deliver_address_invite(
        str(organization.id), address, str(ws_admin.id), str(workspace.id)
    )

    # This organization's own never-activated invitee gets its accept link
    # again (a resend); another organization's inactive or any deactivated
    # account gets nothing.
    expected = {
        "no_account": ["member_invite.html"],
        # An active account gets the link bound to the invite: a password
        # sign-in accepts nothing (``sign_in_proves_mailbox``).
        "active_elsewhere": ["invite_user.html"],
        "former_member_here": ["invite_user.html"],
        "never_activated_here": ["invite_user.html"],
    }.get(case, [])
    assert [args[1] for args in sent_emails] == expected
    if account is not None:
        assert _account_state(account) == before
        return
    created = User.objects.get(email=address)
    assert created.is_active is False
    assert created.organization_id is None
    assert created.organization_role is None
    assert created.config[INVITED_TO_ORGANIZATION_KEY] == str(organization.id)
    assert not OrganizationMembership._base_manager.filter(user=created).exists()
    assert not WorkspaceMembership._base_manager.filter(user=created).exists()


@pytest.mark.integration
@pytest.mark.api
def test_a_pending_account_takes_no_organization_from_the_context(
    ws_admin, organization, workspace, sent_emails
):
    """The delivery task may run with an organization in scope. The account
    it creates still has no home organization (the post_save hook fills an
    empty one from the scope), and the scope is left as it was."""
    from tfc.middleware.workspace_context import get_current_organization

    address = _address("no_account")
    OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=ws_admin,
    )
    set_workspace_context(workspace=workspace, organization=organization, user=ws_admin)

    address_invite.deliver_address_invite(
        str(organization.id), address, str(ws_admin.id), str(workspace.id)
    )

    [mail] = sent_emails
    assert mail[1] == "member_invite.html"
    created = User.objects.get(email=address)
    assert created.organization_id is None
    assert created.config[INVITED_TO_ORGANIZATION_KEY] == str(organization.id)
    assert get_current_organization() == organization


@pytest.mark.integration
@pytest.mark.api
def test_delivery_task_sends_nothing_once_the_invite_is_gone(
    ws_admin, organization, workspace, sent_emails
):
    address = _address("no_account")
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=[],
        invited_by=ws_admin,
    )
    invite.status = InviteStatus.CANCELLED
    invite.save(update_fields=["status"])

    address_invite.deliver_address_invite(
        str(organization.id), address, str(ws_admin.id), None
    )
    # A failure inside the task is logged, never raised.
    address_invite.deliver_address_invite("not-an-id", address, str(ws_admin.id))

    assert sent_emails == []
    assert not User.objects.filter(email=address).exists()


# =============================================================================
# Invite merge
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_expired_invite_is_closed_not_revived(
    endpoint, ws_admin, ws_admin_client, user, organization, workspace
):
    address = _address("no_account")
    old = OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.ADMIN,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
        ],
        invited_by=user,
    )
    OrganizationInvite.objects.filter(id=old.id).update(
        created_at=timezone.now() - timedelta(days=30)
    )
    old.refresh_from_db()
    stamped = old.created_at

    with patch.object(address_invite, "enqueue_invite_delivery"):
        response = _post(ws_admin_client, endpoint, workspace, address)
    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)

    old.refresh_from_db()
    assert old.status == InviteStatus.EXPIRED
    assert old.created_at == stamped
    assert old.level == Level.ADMIN
    fresh = _pending(organization, address)
    assert fresh.id != old.id
    assert fresh.level == Level.VIEWER
    assert fresh.invited_by_id == ws_admin.id
    assert fresh.workspace_access == [
        {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
    ]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_owner_sent_admin_invite_is_left_as_it_is(
    endpoint, ws_admin_client, user, organization, workspace
):
    address = _address("no_account")
    owner_workspace = Workspace.objects.create(
        name="Owner Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.ADMIN,
        workspace_access=[
            {"workspace_id": str(owner_workspace.id), "level": Level.WORKSPACE_ADMIN}
        ],
        invited_by=user,
    )
    invite.refresh_from_db()
    before = (
        invite.level,
        invite.workspace_access,
        invite.created_at,
        invite.invited_by_id,
    )

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = _post(ws_admin_client, endpoint, workspace, address)
    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)

    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert (
        invite.level,
        invite.workspace_access,
        invite.created_at,
        invite.invited_by_id,
    ) == before
    # The invite was left as it is, so nothing is queued for it.
    assert not enqueue.called


_AS_WS_ADMIN = {
    "role": OrganizationRoles.WORKSPACE_ADMIN,
    "org_level": Level.ADMIN,
    "ws_level": Level.WORKSPACE_ADMIN,
}
_AS_MEMBER = {
    "role": OrganizationRoles.WORKSPACE_MEMBER,
    "org_level": Level.ADMIN,
    "ws_level": Level.WORKSPACE_MEMBER,
}
_AS_VIEWER = {
    "role": OrganizationRoles.WORKSPACE_VIEWER,
    "org_level": Level.OWNER,
    "ws_level": Level.WORKSPACE_VIEWER,
}


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_workspace_admin_cannot_raise_the_invite_level(
    endpoint, ws_admin_client, user, organization, workspace
):
    """Below organization Admin an invite stays at the Viewer organization
    level, a request at Workspace Admin is refused, and no workspace entry is
    created or raised to Workspace Admin."""
    address = _address("no_account")
    other_here = Workspace.objects.create(
        name="Other Workspace Here",
        organization=organization,
        is_active=True,
        created_by=user,
    )

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        # Asked for at Workspace Admin: refused, nothing written.
        response = _post(ws_admin_client, endpoint, workspace, address, **_AS_WS_ADMIN)
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert _pending_or_none(organization, address) is None
        assert not enqueue.called

        # Asked for at organization Admin: made at Viewer.
        response = _post(ws_admin_client, endpoint, workspace, address, **_AS_MEMBER)
        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
        invite = _pending(organization, address)
        assert invite.level == Level.VIEWER
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ]

        # A live Viewer invite naming only the caller's workspace: its entry,
        # lowered to Viewer here, is raised to Workspace Member and never
        # lowered.
        invite.workspace_access = [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER},
        ]
        invite.save(update_fields=["workspace_access"])
        for request_levels in (_AS_MEMBER, _AS_VIEWER, _AS_WS_ADMIN):
            response = _post(
                ws_admin_client, endpoint, workspace, address, **request_levels
            )
            assert response.status_code in (
                status.HTTP_200_OK,
                status.HTTP_201_CREATED,
                status.HTTP_403_FORBIDDEN,
            )
        invite.refresh_from_db()
        assert invite.level == Level.VIEWER
        assert invite.workspace_access == [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER},
        ]

        # Once the invite also names a workspace the caller does not manage,
        # held at Workspace Admin, it is not the caller's to change: every
        # request leaves it exactly as it is and queues nothing.
        invite.workspace_access = [
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER},
            {"workspace_id": str(other_here.id), "level": Level.WORKSPACE_ADMIN},
        ]
        invite.save(update_fields=["workspace_access"])
        enqueue.reset_mock()
        for request_levels in (_AS_MEMBER, _AS_VIEWER, _AS_WS_ADMIN):
            response = _post(
                ws_admin_client, endpoint, workspace, address, **request_levels
            )
            assert response.status_code in (
                status.HTTP_200_OK,
                status.HTTP_201_CREATED,
                status.HTTP_403_FORBIDDEN,
            )
        assert not enqueue.called

    invite.refresh_from_db()
    assert invite.level == Level.VIEWER
    assert invite.workspace_access == [
        {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER},
        {"workspace_id": str(other_here.id), "level": Level.WORKSPACE_ADMIN},
    ]


# =============================================================================
# Accept: the only way in, at the invite's level
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_former_admin_is_not_brought_back_by_a_workspace_admin_invite(
    endpoint, ws_admin_client, auth_client, organization, workspace, make_account
):
    """A workspace admin's invite of a removed member gets the usual answer,
    and accepting it brings nobody back: the member stays removed and the
    invite stays pending, refused each time. Only an org Admin or Owner
    brings them back: once the invite is cancelled, Reactivate does."""
    former = make_account("former_member_here")
    before = _account_state(former)

    with patch.object(address_invite, "enqueue_invite_delivery"):
        response = _post(ws_admin_client, endpoint, workspace, former.email)
    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
    body = json.dumps(response.json())
    assert '"invited"' in body
    assert "Former Admin" not in body
    assert _account_state(former) == before
    assert former.get_membership_level(organization) is None
    invite = _pending(organization, former.email)

    # Signing in is the existing account's accept; a second sign-in is
    # refused the same way.
    _idp_sign_in(former)
    _idp_sign_in(former)

    assert _account_state(former) == before
    assert former.get_membership_level(organization) is None
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert invite.accepted_by_id is None

    # The removal is intact: once the invite is cancelled, the Owner can
    # still reactivate the member.
    response = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert _account_state(former) == before
    response = auth_client.post(
        "/accounts/organization/members/reactivate/",
        {"user_id": str(former.id)},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert former.get_membership_level(organization) == Level.ADMIN


@pytest.mark.integration
@pytest.mark.api
def test_new_address_accepts_through_its_link(
    ws_admin, ws_admin_client, organization, workspace, sent_emails
):
    address = _address("no_account")
    with patch.object(address_invite, "enqueue_invite_delivery"):
        _post(ws_admin_client, "workspace_invite", workspace, address)
    address_invite.deliver_address_invite(
        str(organization.id), address, str(ws_admin.id), str(workspace.id)
    )
    account = User.objects.get(email=address)
    assert [args[1] for args in sent_emails] == ["member_invite.html"]

    # The link the email carries.
    context = sent_emails[0][2]
    link = f"/accounts/accept-invitation/{context['uid']}/{context['token']}/"
    client = WorkspaceAwareAPIClient()
    assert client.get(link).status_code == status.HTTP_200_OK
    response = client.post(link, ACCEPT_BODY, format="json")

    assert response.status_code == status.HTTP_200_OK, response.json()
    account.refresh_from_db()
    assert account.is_active is True
    # The legacy field stays empty; the membership is the source of truth.
    assert account.organization_id is None
    assert account.get_membership_level(organization) == Level.VIEWER
    assert _pending_or_none(organization, address) is None


def _pending_or_none(organization, address):
    return OrganizationInvite.objects.filter(
        organization=organization,
        target_email=address,
        status=InviteStatus.PENDING,
    ).first()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("closed", ["expired", "cancelled"])
def test_link_without_an_acceptable_invite_is_refused(
    closed, ws_admin, ws_admin_client, organization, workspace
):
    address = _address("no_account")
    with patch.object(address_invite, "enqueue_invite_delivery"):
        _post(ws_admin_client, "workspace_invite", workspace, address)
    address_invite.deliver_address_invite(
        str(organization.id), address, str(ws_admin.id), str(workspace.id)
    )
    account = User.objects.get(email=address)
    invite = _pending(organization, address)
    # Minted while the invite was live.
    link = _accept_link(account, invite)
    if closed == "expired":
        OrganizationInvite.objects.filter(id=invite.id).update(
            created_at=timezone.now() - timedelta(days=30)
        )
    else:
        OrganizationInvite.objects.filter(id=invite.id).update(
            status=InviteStatus.CANCELLED
        )

    client = WorkspaceAwareAPIClient()
    preview = client.get(link)
    response = client.post(link, ACCEPT_BODY, format="json")

    assert preview.status_code == status.HTTP_400_BAD_REQUEST
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    account.refresh_from_db()
    assert account.is_active is False
    assert account.activated_at is None
    assert not OrganizationMembership._base_manager.filter(user=account).exists()


# =============================================================================
# Addresses, members and the Admin path
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_padded_address_is_the_same_address(
    ws_admin_client, organization, workspace, user
):
    member = User.objects.create_user(
        email="member-here@example.com",
        password="memberpassword123",
        name="Member Here",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )

    with (
        patch.object(
            address_invite, "upsert_pending_invite", return_value=(None, True)
        ) as upsert,
        patch.object(address_invite, "enqueue_invite_delivery"),
    ):
        for raw in (" Casey.Invitee@Example.COM ", "casey.invitee@example.com"):
            _post(ws_admin_client, "workspace_members", workspace, raw)
        added = _post(
            ws_admin_client, "workspace_members", workspace, " MEMBER-here@Example.com "
        )

    assert [c.kwargs["email"] for c in upsert.call_args_list] == [
        "casey.invitee@example.com",
        "casey.invitee@example.com",
    ]
    assert added.status_code == status.HTTP_201_CREATED, added.json()
    [row] = added.json()["result"]["added_users"]
    assert row["action"] == "added"
    assert User.objects.filter(email__iexact="casey.invitee@example.com").count() == 0


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_active_member_keeps_the_existing_flow(
    endpoint, ws_admin_client, organization, workspace, other_org
):
    """An active member here whose legacy organization names another one is
    handled as a member, not invited; no invite is written."""
    member = User.objects.create_user(
        email="multi-org-member@example.com",
        password="memberpassword123",
        name="Multi Org Member",
        organization=other_org,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = _post(ws_admin_client, endpoint, workspace, member.email)

    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
    result = response.json()["result"]
    if endpoint == "workspace_members":
        assert [row["action"] for row in result["added_users"]] == ["added"]
    elif endpoint == "workspace_invite":
        assert [row["status"] for row in result["results"]] == ["added"]
    else:
        assert result["invited"] == []
        assert result["already_members"] == [member.email]
    assert not enqueue.called
    assert not OrganizationInvite.objects.filter(
        organization=organization, target_email__iexact=member.email
    ).exists()
    assert member.get_membership_level(organization) == Level.MEMBER


@pytest.mark.integration
@pytest.mark.api
def test_owner_path_is_unchanged(auth_client, workspace, make_account):
    """Organization Owner/Admin: the existing answers stay as they were."""
    account = make_account("active_elsewhere")

    response = _post(auth_client, "workspace_invite", workspace, account.email)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "another organization" in str(response.json())


# =============================================================================
# Invite links
# =============================================================================


def _invite_rows(client, workspace):
    response = client.get(f"/accounts/workspace/{workspace.id}/members/")
    assert response.status_code == status.HTTP_200_OK, response.json()
    return {
        row["email"]: row
        for row in response.json()["result"]["results"]
        if row["type"] == "invite"
    }


@pytest.mark.integration
@pytest.mark.api
def test_invite_links_are_for_admins_and_this_organizations_accounts(
    monkeypatch,
    ws_admin,
    ws_admin_client,
    auth_client,
    organization,
    workspace,
    other_org,
    make_account,
):
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: True)
    new_address = _address("no_account")
    pending_elsewhere = make_account("inactive_elsewhere")
    with patch.object(address_invite, "enqueue_invite_delivery"):
        for address in (new_address, pending_elsewhere.email):
            response = _post(ws_admin_client, "workspace_invite", workspace, address)
            assert response.status_code == status.HTTP_200_OK, response.json()
    address_invite.deliver_address_invite(
        str(organization.id), new_address, str(ws_admin.id), str(workspace.id)
    )
    created = User.objects.get(email=new_address)

    # A workspace admin sees no link on any invite.
    for row in _invite_rows(ws_admin_client, workspace).values():
        assert "invite_link" not in row

    # The owner sees the link for the account created for this invite, and
    # none built from the other organization's account.
    owner_rows = _invite_rows(auth_client, workspace)
    assert "/auth/jwt/invitation/accept/" in owner_rows[new_address]["invite_link"]
    assert "invite_link" not in owner_rows[pending_elsewhere.email]

    links = build_invite_links([new_address, pending_elsewhere.email], organization)
    assert set(links) == {new_address}
    created_uid = urlsafe_base64_encode(force_bytes(created.pk))
    assert build_invite_links([new_address], other_org) == {}
    elsewhere_uid = urlsafe_base64_encode(force_bytes(pending_elsewhere.pk))
    assert all(elsewhere_uid not in link for link in links.values())
    assert created_uid in links[new_address]


@pytest.mark.integration
@pytest.mark.api
def test_invite_email_carries_no_link_to_another_organizations_account(
    user, organization, other_org, other_owner, make_account, sent_emails
):
    account = make_account("inactive_elsewhere")

    send_invite_email(account.email, organization, user)
    send_invite_email(account.email, other_org, other_owner)

    [here, elsewhere] = sent_emails
    assert here[1] == "existing_user_invite.html"
    assert "invite_link" not in here[2]
    assert elsewhere[1] == "invite_user.html"
    assert "invite_link" in elsewhere[2]


# =============================================================================
# Workspace grants to active members
# =============================================================================

_ROLE_FOR_LEVEL = {
    Level.WORKSPACE_ADMIN: OrganizationRoles.WORKSPACE_ADMIN,
    Level.WORKSPACE_MEMBER: OrganizationRoles.WORKSPACE_MEMBER,
    Level.WORKSPACE_VIEWER: OrganizationRoles.WORKSPACE_VIEWER,
}


def _ask(client, endpoint, workspace, address, level):
    return _post(
        client,
        endpoint,
        workspace,
        address,
        role=_ROLE_FOR_LEVEL[level],
        ws_level=level,
    )


def _member_here(email, organization, workspace, ws_level, invited_by):
    """An active member of the organization (org Member) with ``ws_level`` in
    ``workspace``; returns the account and its workspace row."""
    account = User.objects.create_user(
        email=email,
        password="memberpassword123",
        name="Member Here",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        invited_by=invited_by,
        is_active=True,
    )
    row = WorkspaceMembership._base_manager.create(
        workspace=workspace,
        user=account,
        role=Level.to_ws_role(ws_level),
        level=ws_level,
        organization_membership=org_row,
        invited_by=invited_by,
        is_active=True,
    )
    return account, row


def _ws_row_state(row):
    row.refresh_from_db()
    return (row.is_active, row.deleted, row.level, row.role, row.invited_by_id)


def _assert_refused_and_nothing_written(response, before, organization, fresh):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert get_error_message(address_invite.GRANT_REFUSED_ERROR) in str(response.json())
    assert _rows_snapshot() == before
    assert _pending_or_none(organization, fresh) is None


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_workspace_admin_cannot_make_a_member_workspace_admin(
    endpoint, ws_admin_client, user, organization, workspace
):
    member, row = _member_here(
        "member-here@example.com", organization, workspace, Level.WORKSPACE_MEMBER, user
    )
    row_before = _ws_row_state(row)
    before = _rows_snapshot()

    # The member alone, so the refusal can only come from the member path:
    # a fresh address in the batch would be refused by itself.
    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = _ask(
            ws_admin_client, endpoint, workspace, member.email, Level.WORKSPACE_ADMIN
        )

    _assert_refused_and_nothing_written(
        response, before, organization, _address("no_account")
    )
    assert not enqueue.called
    assert _ws_row_state(row) == row_before
    assert not OrganizationInvite.objects.filter(
        organization=organization, target_email__iexact=member.email
    ).exists()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_workspace_admin_cannot_change_a_peer_workspace_admin(
    endpoint, ws_admin_client, user, organization, workspace
):
    peer, row = _member_here(
        "peer-admin@example.com", organization, workspace, Level.WORKSPACE_ADMIN, user
    )
    row_before = _ws_row_state(row)
    fresh = _address("no_account")
    before = _rows_snapshot()

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = _ask(
            ws_admin_client,
            endpoint,
            workspace,
            [fresh, peer.email],
            Level.WORKSPACE_VIEWER,
        )

    # The whole batch is refused: the fresh address gets no invite either.
    _assert_refused_and_nothing_written(response, before, organization, fresh)
    assert not enqueue.called
    assert _ws_row_state(row) == row_before


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_workspace_admin_never_lowers_a_member_or_rewrites_invited_by(
    endpoint, ws_admin_client, user, organization, workspace
):
    member, row = _member_here(
        "member-here@example.com", organization, workspace, Level.WORKSPACE_MEMBER, user
    )
    viewer, viewer_row = _member_here(
        "viewer-here@example.com", organization, workspace, Level.WORKSPACE_VIEWER, user
    )

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        lower = _ask(
            ws_admin_client, endpoint, workspace, member.email, Level.WORKSPACE_VIEWER
        )
        raise_ = _ask(
            ws_admin_client, endpoint, workspace, viewer.email, Level.WORKSPACE_MEMBER
        )

    assert lower.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
    assert raise_.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
    assert not enqueue.called
    # Asked for lower: unchanged.
    assert _ws_row_state(row) == (
        True,
        False,
        Level.WORKSPACE_MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        user.id,
    )
    # Asked for higher, below Workspace Admin: raised, invited_by kept.
    assert _ws_row_state(viewer_row) == (
        True,
        False,
        Level.WORKSPACE_MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        user.id,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_organization_owner_can_still_set_workspace_roles(
    endpoint, auth_client, user, organization, workspace
):
    """Organization Admin/Owner paths are unchanged: raise a member to
    Workspace Admin, lower a Workspace Admin, lower a member."""
    member, member_row = _member_here(
        "member-here@example.com", organization, workspace, Level.WORKSPACE_MEMBER, user
    )
    peer, peer_row = _member_here(
        "peer-admin@example.com", organization, workspace, Level.WORKSPACE_ADMIN, user
    )
    low, low_row = _member_here(
        "low-member@example.com", organization, workspace, Level.WORKSPACE_MEMBER, user
    )

    for account, level in (
        (member, Level.WORKSPACE_ADMIN),
        (peer, Level.WORKSPACE_VIEWER),
        (low, Level.WORKSPACE_VIEWER),
    ):
        response = _ask(auth_client, endpoint, workspace, account.email, level)
        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ), response.json()

    assert _ws_row_state(member_row)[3] == OrganizationRoles.WORKSPACE_ADMIN
    assert _ws_row_state(peer_row)[3] == OrganizationRoles.WORKSPACE_VIEWER
    assert _ws_row_state(low_row)[3] == OrganizationRoles.WORKSPACE_VIEWER


# =============================================================================
# Organization Admin+ and accounts created for an invite
# =============================================================================


def _invited_by_workspace_admin(ws_admin_client, ws_admin, organization, workspace):
    """An address a workspace admin invited, whose delivery task has run: an
    inactive account with no home organization."""
    address = _address("no_account")
    with patch.object(address_invite, "enqueue_invite_delivery"):
        response = _post(ws_admin_client, "workspace_invite", workspace, address)
    assert response.status_code == status.HTTP_200_OK, response.json()
    address_invite.deliver_address_invite(
        str(organization.id), address, str(ws_admin.id), str(workspace.id)
    )
    account = User.objects.get(email=address)
    assert account.organization_id is None
    return account


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["workspace_members", "workspace_invite"])
def test_owner_adds_an_address_a_workspace_admin_invited(
    endpoint, ws_admin, ws_admin_client, auth_client, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    other = "second.person@batch.example.com"

    response = _post(auth_client, endpoint, workspace, [account.email, other])

    assert response.status_code in (
        status.HTTP_200_OK,
        status.HTTP_201_CREATED,
    ), response.json()
    assert "errors" not in response.json()["result"]
    assert User.objects.filter(email__iexact=account.email).count() == 1
    assert User.objects.filter(email__iexact=other).count() == 1
    # The attach writes no membership before the accept: the account's
    # invite here is refreshed instead.
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=organization
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user=account, workspace__organization=organization
    ).exists()
    invite = _pending(organization, account.email)
    assert not invite.is_expired
    # A link for its live invite still opens.
    link = _accept_link(account, invite)
    assert WorkspaceAwareAPIClient().get(link).status_code == status.HTTP_200_OK


@pytest.mark.integration
@pytest.mark.api
def test_a_link_answers_only_for_the_invite_it_was_built_for(
    monkeypatch,
    ws_admin,
    ws_admin_client,
    auth_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """This organization invites X, which creates X's account; that invite
    expires but stays pending; another organization invites X. No link this
    organization can build or hold activates X into the other one. The other
    organization's own link, sent to the address, does."""
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: True)
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    here = _pending(organization, account.email)
    link_for_here = _accept_link(account, here)
    OrganizationInvite.objects.filter(id=here.id).update(
        created_at=timezone.now() - timedelta(days=30)
    )
    elsewhere = OrganizationInvite.objects.create(
        organization=other_org,
        target_email=account.email,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(other_workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=other_owner,
    )

    # No link is built for the expired invite here.
    assert build_invite_links([account.email], organization) == {}
    for row in _invite_rows(auth_client, workspace).values():
        assert "invite_link" not in row

    # Neither the link minted for the invite here nor the account's own token
    # answers for the other organization's invite.
    client = WorkspaceAwareAPIClient()
    for link in (link_for_here, _accept_link(account)):
        assert client.get(link).status_code == status.HTTP_400_BAD_REQUEST
        response = client.post(link, ACCEPT_BODY, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
    account.refresh_from_db()
    assert account.is_active is False
    assert account.get_membership_level(other_org) is None
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.PENDING

    # The other organization's link, as its delivery sends it to the address.
    address_invite.deliver_address_invite(
        str(other_org.id), account.email, str(other_owner.id), str(other_workspace.id)
    )
    [mail] = [args for args in sent_emails if args[1] == "invite_user.html"]
    uid, token = mail[2]["invite_link"].rstrip("/").split("/")[-2:]
    link = f"/accounts/accept-invitation/{uid}/{token}/"
    preview = client.get(link)
    response = client.post(link, ACCEPT_BODY, format="json")

    assert preview.status_code == status.HTTP_200_OK, preview.json()
    assert preview.json()["org_name"] == other_org.name
    assert response.status_code == status.HTTP_200_OK, response.json()
    account.refresh_from_db()
    assert account.is_active is True
    assert account.get_membership_level(other_org) == Level.VIEWER
    assert account.get_membership_level(organization) is None


@pytest.mark.integration
@pytest.mark.api
def test_owner_reinvite_after_expiry_sends_a_link_that_works(
    ws_admin, ws_admin_client, auth_client, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    OrganizationInvite.objects.filter(organization=organization).update(
        created_at=timezone.now() - timedelta(days=30)
    )

    response = _post(auth_client, "organization_invite", workspace, account.email)
    assert response.status_code == status.HTTP_200_OK, response.json()

    invite = _pending(organization, account.email)
    assert not invite.is_expired
    response = WorkspaceAwareAPIClient().post(
        _accept_link(account, invite), ACCEPT_BODY, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    account.refresh_from_db()
    assert account.is_active is True
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_legacy_invitee_with_an_expired_invite_is_refused(
    user, organization, workspace
):
    account = User.objects.create_user(
        email="legacy-invitee@example.com",
        password="legacypassword123",
        name="Legacy Invitee",
        organization=organization,
        invited_by=user,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=account.email,
        level=Level.VIEWER,
        workspace_access=[],
        invited_by=user,
    )
    OrganizationInvite.objects.filter(id=invite.id).update(
        created_at=timezone.now() - timedelta(days=30)
    )

    client = WorkspaceAwareAPIClient()
    link = _accept_link(account)
    preview = client.get(link)
    response = client.post(link, ACCEPT_BODY, format="json")

    assert preview.status_code == status.HTTP_400_BAD_REQUEST
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    account.refresh_from_db()
    assert account.is_active is False
    assert account.activated_at is None


# =============================================================================
# After commit
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_nothing_is_queued_when_the_transaction_rolls_back(
    ws_admin, organization, workspace, django_capture_on_commit_callbacks
):
    address = _address("no_account")
    with (
        patch("tfc.temporal.drop_in.start_activity") as start,
        django_capture_on_commit_callbacks(execute=True) as callbacks,
    ):
        with pytest.raises(RuntimeError), transaction.atomic():
            address_invite.invite_address(
                email=address,
                organization=organization,
                workspace_access=[
                    {"workspace_id": workspace.id, "level": Level.WORKSPACE_MEMBER}
                ],
                invited_by=ws_admin,
            )
            raise RuntimeError("rolled back")

    assert callbacks == []
    assert not start.called
    assert _pending_or_none(organization, address) is None


@pytest.mark.integration
@pytest.mark.api
def test_a_failed_dispatch_keeps_the_invite_and_the_answer(
    ws_admin_client, organization, workspace, django_capture_on_commit_callbacks
):
    """Contract: a dispatch that fails after commit is logged by class only.
    The invite row stays, the answer is the usual one, and nothing retries it
    by itself; a resend queues it again."""
    address = _address("no_account")
    with patch(
        "tfc.temporal.drop_in.start_activity", side_effect=RuntimeError("down")
    ) as start:
        with django_capture_on_commit_callbacks(execute=True):
            response = _post(ws_admin_client, "workspace_invite", workspace, address)

    assert start.called
    assert response.status_code == status.HTTP_200_OK, response.json()
    [result] = response.json()["result"]["results"]
    assert result["status"] == "invited"
    assert _pending(organization, address).level == Level.VIEWER


# =============================================================================
# Pending invites the caller may not change
# =============================================================================

CANCEL_URL = "/accounts/organization/invite/cancel/"
REACTIVATE_URL = "/accounts/organization/members/reactivate/"


def _invite_state(invite):
    invite.refresh_from_db()
    return (
        invite.status,
        invite.level,
        invite.workspace_access,
        invite.created_at,
        invite.invited_by_id,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_an_invite_the_caller_may_not_change_gets_the_usual_answer(
    endpoint, ws_admin_client, user, organization, workspace
):
    """A live Viewer invite from the Owner that names a workspace the caller
    does not manage: the request gets the answer a fresh address gets, the
    invite is left as it is, nothing is queued, and the caller gains no
    resend or cancel over it."""
    other_here = Workspace.objects.create(
        name="Other Workspace Here",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    address = _address("owner_sent")
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(other_here.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=user,
    )
    before = _invite_state(invite)
    fresh = _address("no_account")

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        expected = _post(ws_admin_client, endpoint, workspace, fresh)
        assert enqueue.call_count == 1
        enqueue.reset_mock()
        response = _post(ws_admin_client, endpoint, workspace, address)

    assert not enqueue.called
    assert response.status_code == expected.status_code
    assert _normalised(response.json(), address) == _normalised(expected.json(), fresh)
    assert _invite_state(invite) == before

    resend = ws_admin_client.post(
        RESEND_URL, {"invite_id": str(invite.id)}, format="json"
    )
    cancel = ws_admin_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )
    assert resend.status_code == status.HTTP_403_FORBIDDEN, resend.json()
    assert cancel.status_code == status.HTTP_403_FORBIDDEN, cancel.json()
    assert _invite_state(invite) == before


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_repeated_request_queues_no_second_delivery(
    endpoint, ws_admin_client, organization, workspace
):
    """Delivery is queued only by the call that created or changed the
    invite; asking again for the same thing changes nothing."""
    address = _address("no_account")

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        first = _post(ws_admin_client, endpoint, workspace, address)
        second = _post(ws_admin_client, endpoint, workspace, address)

    assert first.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
    assert second.status_code == first.status_code
    assert second.json() == first.json()
    assert enqueue.call_count == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("canceller", ["workspace_admin", "owner"])
def test_cancelling_a_workspace_admin_invite_keeps_a_removed_members_rows(
    canceller, ws_admin_client, auth_client, organization, workspace, make_account
):
    former = make_account("former_member_here")
    before = _account_state(former)
    with patch.object(address_invite, "enqueue_invite_delivery"):
        response = _post(ws_admin_client, "workspace_invite", workspace, former.email)
    assert response.status_code == status.HTTP_200_OK, response.json()
    invite = _pending(organization, former.email)

    client = ws_admin_client if canceller == "workspace_admin" else auth_client
    response = client.delete(CANCEL_URL, {"invite_id": str(invite.id)}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    # The removed member's rows are left exactly as they were.
    assert _account_state(former) == before
    response = auth_client.post(
        REACTIVATE_URL, {"user_id": str(former.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert former.get_membership_level(organization) == Level.ADMIN


# =============================================================================
# Organization Admin+ adding an account created for an invite
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_org_admin_cannot_attach_an_invited_account_as_owner(
    ws_admin, ws_admin_client, org_admin_client, auth_client, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    invite = _pending(organization, account.email)
    invite_before = _invite_state(invite)
    other = "second.person@batch.example.com"
    before = _rows_snapshot()

    # The other address comes first: the refusal still writes nothing.
    response = _post(
        org_admin_client,
        "workspace_members",
        workspace,
        [other, account.email],
        role=OrganizationRoles.OWNER,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert _rows_snapshot() == before
    assert _invite_state(invite) == invite_before
    assert _pending_or_none(organization, other) is None

    # The Owner may: the check lets the attach write the invite at Owner.
    response = _post(
        auth_client,
        "workspace_members",
        workspace,
        account.email,
        role=OrganizationRoles.OWNER,
    )
    assert response.status_code != status.HTTP_403_FORBIDDEN, response.json()
    assert _pending(organization, account.email).level == Level.OWNER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["workspace_members", "workspace_invite"])
def test_org_admin_cannot_overwrite_an_invite_they_do_not_outrank_by_attaching(
    endpoint, ws_admin, ws_admin_client, org_admin_client, user, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    invite = _pending(organization, account.email)
    invite.level = Level.ADMIN
    invite.invited_by = user
    invite.save(update_fields=["level", "invited_by"])
    invite_before = _invite_state(invite)
    before = _rows_snapshot()

    response = _post(org_admin_client, endpoint, workspace, account.email)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert _rows_snapshot() == before
    assert _invite_state(invite) == invite_before


@pytest.mark.integration
@pytest.mark.api
def test_org_admin_adds_an_invited_address_after_it_accepted(
    ws_admin, ws_admin_client, org_admin_client, user, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    accepted = WorkspaceAwareAPIClient().post(
        _accept_link(account, _pending(organization, account.email)),
        ACCEPT_BODY,
        format="json",
    )
    assert accepted.status_code == status.HTTP_200_OK, accepted.json()
    account.refresh_from_db()
    assert account.is_active is True
    assert account.organization_id is None
    second = Workspace.objects.create(
        name="Second Workspace Here",
        organization=organization,
        is_active=True,
        created_by=user,
    )

    response = org_admin_client.post(
        "/accounts/workspace/invite/",
        {
            "emails": [account.email],
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "workspace_ids": [str(second.id)],
            "select_all": False,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    [result] = response.json()["result"]["results"]
    assert result["status"] == "added"
    assert WorkspaceMembership._base_manager.filter(
        user=account, workspace=second, is_active=True, deleted=False
    ).exists()
    assert User.objects.filter(email__iexact=account.email).count() == 1


@pytest.mark.integration
@pytest.mark.api
def test_a_deactivated_account_is_never_attached(
    ws_admin, ws_admin_client, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    assert address_invite.invite_created_account(account.email) == account

    # Inactive after having been active: turned off, not awaiting activation.
    User.objects.filter(pk=account.pk).update(activated_at=timezone.now())
    account.refresh_from_db()
    assert account.is_deactivated

    assert address_invite.invite_created_account(account.email) is None


# =============================================================================
# Legacy /accounts/user/role/update/ below organization Admin
# =============================================================================

ROLE_UPDATE_URL = "/accounts/user/role/update/"


def _role_update(client, account, role, workspace):
    return client.post(
        ROLE_UPDATE_URL,
        {
            "user_id": str(account.id),
            "new_role": role,
            "workspace_id": str(workspace.id),
        },
        format="json",
    )


@pytest.mark.integration
@pytest.mark.api
def test_role_update_cannot_rewrite_an_invite_the_caller_could_not_send(
    ws_admin_client, user, organization, workspace
):
    """A pending invitee whose invite, sent by the Owner, offers org Member:
    a workspace admin below org Admin may not rewrite that invite."""
    invitee = User.objects.create_user(
        email="pending-role@example.com",
        password="pendingpassword123",
        name="Pending Role",
        organization=organization,
        invited_by=user,
        is_active=False,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=invitee,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        invited_by=user,
        is_active=False,
    )
    WorkspaceMembership._base_manager.create(
        workspace=workspace,
        user=invitee,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        organization_membership=org_row,
        invited_by=user,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=invitee.email,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
        ],
        invited_by=user,
    )
    invite_before = _invite_state(invite)
    before = _rows_snapshot()

    response = _role_update(
        ws_admin_client, invitee, OrganizationRoles.WORKSPACE_MEMBER, workspace
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert InviteGrantRefused.message in str(response.json())
    assert _invite_state(invite) == invite_before
    assert _rows_snapshot() == before


@pytest.mark.integration
@pytest.mark.api
def test_role_update_cannot_make_a_member_workspace_admin(
    ws_admin_client, user, organization, workspace
):
    member, row = _member_here(
        "member-here@example.com", organization, workspace, Level.WORKSPACE_MEMBER, user
    )
    row_before = _ws_row_state(row)

    response = _role_update(
        ws_admin_client, member, OrganizationRoles.WORKSPACE_ADMIN, workspace
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert _ws_row_state(row) == row_before


# =============================================================================
# Workspace grants: levels and repeats
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_a_legacy_member_is_not_lowered_by_a_workspace_grant(
    endpoint, ws_admin_client, organization, workspace
):
    """An active account whose only tie here is the legacy organization
    field, as Member: the grant gives the workspace and keeps org Member."""
    legacy = User.objects.create_user(
        email="legacy-member@example.com",
        password="legacypassword123",
        name="Legacy Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    assert not OrganizationMembership._base_manager.filter(user=legacy).exists()
    assert legacy.get_membership_level(organization) == Level.MEMBER

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = _ask(
            ws_admin_client, endpoint, workspace, legacy.email, Level.WORKSPACE_MEMBER
        )

    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED)
    assert not enqueue.called
    assert legacy.get_membership_level(organization) == Level.MEMBER
    row = WorkspaceMembership._base_manager.get(user=legacy, workspace=workspace)
    assert (row.is_active, row.level) == (True, Level.WORKSPACE_MEMBER)


@pytest.mark.integration
@pytest.mark.api
def test_every_entry_of_a_repeated_address_is_checked(
    ws_admin_client, organization, workspace
):
    """A repeated address is taken at the highest level asked for it, and a
    repeat with a role that is not one is answered, in either order."""
    address = _address("no_account")
    url = f"/accounts/workspaces/{workspace.id}/members/"
    before = _rows_snapshot()

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        raised = ws_admin_client.post(
            url,
            {
                "users": [
                    {"email": address, "role": OrganizationRoles.WORKSPACE_MEMBER},
                    {
                        "email": address.upper(),
                        "role": OrganizationRoles.WORKSPACE_ADMIN,
                    },
                ]
            },
            format="json",
        )
        unknown = ws_admin_client.post(
            url,
            {
                "users": [
                    {"email": address, "role": OrganizationRoles.WORKSPACE_MEMBER},
                    {"email": address, "role": "not_a_role"},
                ]
            },
            format="json",
        )

    _assert_refused_and_nothing_written(raised, before, organization, address)
    assert unknown.status_code == status.HTTP_400_BAD_REQUEST, unknown.json()
    assert _pending_or_none(organization, address) is None
    assert not enqueue.called


# =============================================================================
# Cancel and accept read the sender's rank stored when the invite was sent
# =============================================================================


def _change_rank(sender, organization, change):
    """Change the sender's organization row after the invite went out."""
    rows = OrganizationMembership._base_manager.filter(
        user=sender, organization=organization
    )
    if change == "demoted":
        rows.update(level=Level.MEMBER, role=OrganizationRoles.MEMBER)
    elif change == "removed":
        rows.update(is_active=False)
    elif change == "promoted":
        rows.update(level=Level.ADMIN, role=OrganizationRoles.ADMIN)


def _invited_by_org_admin(org_admin_client, organization, workspace, make_account):
    """An account active in another organization, invited by an org Admin:
    the legacy dual write leaves it an inactive row here, waiting on the
    invite."""
    account = make_account("active_elsewhere")
    response = _post(org_admin_client, "organization_invite", workspace, account.email)
    assert response.status_code == status.HTTP_200_OK, response.json()
    invite = _pending(organization, account.email)
    waiting = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (waiting.is_active, waiting.deleted) == (False, False)
    return account, invite


def _invited_by_ws_admin(ws_admin_client, workspace, account):
    with patch.object(address_invite, "enqueue_invite_delivery"):
        response = _post(ws_admin_client, "workspace_invite", workspace, account.email)
    assert response.status_code == status.HTTP_200_OK, response.json()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("change", ["unchanged", "demoted", "removed"])
def test_cancel_keeps_the_waiting_row_of_an_admin_sent_invite(
    change,
    org_admin,
    org_admin_client,
    auth_client,
    organization,
    workspace,
    make_account,
):
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    _change_rank(org_admin, organization, change)

    response = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    # An Owner's cancel keeps the row waiting on the invite, inactive, as
    # every exit from Pending does.
    row = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("change", ["unchanged", "promoted"])
def test_cancel_keeps_a_removed_members_rows_after_the_sender_is_promoted(
    change,
    ws_admin,
    ws_admin_client,
    auth_client,
    organization,
    workspace,
    make_account,
):
    former = make_account("former_member_here")
    before = _account_state(former)
    _invited_by_ws_admin(ws_admin_client, workspace, former)
    invite = _pending(organization, former.email)
    _change_rank(ws_admin, organization, change)

    response = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert _account_state(former) == before
    response = auth_client.post(
        REACTIVATE_URL, {"user_id": str(former.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert former.get_membership_level(organization) == Level.ADMIN


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("change", ["unchanged", "demoted", "removed"])
def test_sign_in_accepts_an_admin_sent_invite_whatever_the_sender_is_now(
    change, org_admin, org_admin_client, organization, workspace, make_account
):
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    _change_rank(org_admin, organization, change)

    # Signing in is the existing account's accept.
    _idp_sign_in(account)

    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert invite.accepted_by_id == account.id
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("change", ["unchanged", "promoted"])
def test_sign_in_does_not_bring_back_a_removed_member_after_the_sender_is_promoted(
    change, ws_admin, ws_admin_client, organization, workspace, make_account
):
    former = make_account("former_member_here")
    before = _account_state(former)
    _invited_by_ws_admin(ws_admin_client, workspace, former)
    invite = _pending(organization, former.email)
    _change_rank(ws_admin, organization, change)

    _idp_sign_in(former)

    assert _account_state(former) == before
    assert former.get_membership_level(organization) is None
    invite.refresh_from_db()
    # Refused, not cancelled: the invite stays pending.
    assert invite.status == InviteStatus.PENDING
    assert invite.accepted_by_id is None
    assert invite.sent_by_org_admin is False


# =============================================================================
# InviteCreate's org Admin path and pending invites
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_org_admin_cannot_overwrite_an_owner_invite_through_invite_create(
    org_admin_client, auth_client, user, organization, workspace
):
    address = _address("owner_sent")
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.OWNER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_ADMIN}
        ],
        invited_by=user,
    )
    invite_before = _invite_state(invite)
    other = "second.person@batch.example.com"
    before = _rows_snapshot()

    # The other address comes first: the refusal still writes nothing.
    response = _post(
        org_admin_client, "organization_invite", workspace, [other, address]
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert InviteGrantRefused.message in str(response.json())
    assert _invite_state(invite) == invite_before
    assert _rows_snapshot() == before
    assert _pending_or_none(organization, other) is None

    # The Owner outranks it and may replace it.
    response = _post(auth_client, "organization_invite", workspace, address)
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert _pending(organization, address).level == Level.VIEWER


# =============================================================================
# A link bound to one invite activates that invite only
# =============================================================================


ACCEPT_WITH_TOKEN_URL = "/accounts/organization/invite/accept/"


def _sign_in(email, password=NEW_PASSWORD):
    """A session from the normal login view, with no second factor."""
    response = WorkspaceAwareAPIClient().post(
        "/accounts/token/", {"email": email, "password": password}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert "access" in response.json(), response.json()
    return response.json()


def _accept_with_token(access, token):
    client = WorkspaceAwareAPIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client.post(ACCEPT_WITH_TOKEN_URL, {"token": token}, format="json")


def _assert_refused_accept(response):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    assert response.json()["message"] == "This invitation cannot be accepted."


def _assert_sign_in_required(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    body = response.json()
    assert body["code"] == "sign_in_required"
    assert "access" not in body
    assert "refresh" not in body


def _active_with_invite_elsewhere(
    ws_admin_client,
    ws_admin,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """An account created for this organization's invite, activated through
    this organization's link, which returned a session; then another
    organization invites it and mails its bound link. Returns the account,
    the other invite, the link session and the mailed link and token."""
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    activated = WorkspaceAwareAPIClient().post(
        _accept_link(account, _pending(organization, account.email)),
        ACCEPT_BODY,
        format="json",
    )
    assert activated.status_code == status.HTTP_200_OK, activated.json()
    account.refresh_from_db()
    elsewhere = _invite_elsewhere(
        other_org, other_workspace, other_owner, account.email
    )
    sent_emails.clear()
    address_invite.deliver_address_invite(
        str(other_org.id), account.email, str(other_owner.id), str(other_workspace.id)
    )
    [mail] = [args for args in sent_emails if args[1] == "invite_user.html"]
    uid, token = mail[2]["invite_link"].rstrip("/").split("/")[-2:]
    link = f"/accounts/accept-invitation/{uid}/{token}/"
    return account, elsewhere, activated.json(), link, token


def _assert_not_accepted(account, elsewhere, other_org):
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.PENDING
    assert elsewhere.accepted_by_id is None
    assert account.get_membership_level(other_org) is None
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=other_org
    ).exists()


@pytest.mark.integration
@pytest.mark.api
def test_a_bound_link_activates_only_its_own_invite(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """An account created for this organization's invite also has another
    organization's invite pending. Activating it through this organization's
    link, then signing in, makes it a member here only, and the other invite
    stays pending. The other organization's mail carries the link bound to
    its own invite. For the now active account that link records nothing;
    after a normal sign-in, its token under that session accepts."""
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    here = _pending(organization, account.email)
    elsewhere = OrganizationInvite.objects.create(
        organization=other_org,
        target_email=account.email,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(other_workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=other_owner,
    )

    client = WorkspaceAwareAPIClient()
    response = client.post(_accept_link(account, here), ACCEPT_BODY, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()

    # Signing in, or the open session loading its organizations, comes next.
    account.refresh_from_db()
    _idp_sign_in(account)

    assert account.is_active is True
    assert account.get_membership_level(organization) == Level.VIEWER
    assert account.get_membership_level(other_org) is None
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.PENDING

    # The other organization's delivery sends its own bound link.
    sent_emails.clear()
    address_invite.deliver_address_invite(
        str(other_org.id), account.email, str(other_owner.id), str(other_workspace.id)
    )
    [mail] = [args for args in sent_emails if args[1] == "invite_user.html"]
    uid, token = mail[2]["invite_link"].rstrip("/").split("/")[-2:]
    before = _account_state(account)
    response = client.post(
        f"/accounts/accept-invitation/{uid}/{token}/",
        {"new_password": "Other-Pass-9312!", "repeat_password": "Other-Pass-9312!"},
        format="json",
    )

    _assert_sign_in_required(response)
    assert _account_state(account) == before
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.PENDING

    session = _sign_in(account.email)
    response = _accept_with_token(session["access"], token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(other_org) == Level.VIEWER
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.ACCEPTED
    assert elsewhere.accepted_by_id == account.id


# =============================================================================
# Folded follow-ups
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_members_endpoint_refuses_a_deactivated_invited_account_up_front(
    ws_admin, ws_admin_client, auth_client, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    User.objects.filter(pk=account.pk).update(activated_at=timezone.now())
    account.refresh_from_db()
    assert account.is_deactivated
    other = "second.person@batch.example.com"
    before = _rows_snapshot()

    response = _post(
        auth_client, "workspace_members", workspace, [other, account.email]
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    body = json.dumps(response.json())
    assert get_error_message("CANNOT_INVITE_ADDRESS") in body
    assert account.email not in body
    assert "constraint" not in body.lower()
    assert "duplicate" not in body.lower()
    assert _rows_snapshot() == before


@pytest.mark.integration
@pytest.mark.api
def test_a_concurrently_created_invite_is_merged_only_when_it_may_be_overwritten(
    ws_admin, user, organization, workspace
):
    """Another request created the pending invite between this call's read
    and its insert. It offers Viewer but names a workspace the caller does
    not administer, so the caller may not overwrite it and it is left as it
    is."""
    other_here = Workspace.objects.create(
        name="Other Workspace Here",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    address = _address("no_account")
    competing = OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(other_here.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=user,
    )
    before = _invite_state(competing)
    original_first = QuerySet.first
    reads = []

    def first_misses_once(queryset):
        # The first read runs before the other request's insert.
        reads.append(queryset)
        if len(reads) == 1:
            return None
        return original_first(queryset)

    with (
        patch.object(QuerySet, "first", first_misses_once),
        patch.object(
            OrganizationInvite.objects,
            "create",
            side_effect=IntegrityError("concurrent insert"),
        ),
    ):
        invite, changed = address_invite.upsert_pending_invite(
            organization=organization,
            email=address,
            workspace_access=[
                {"workspace_id": workspace.id, "level": Level.WORKSPACE_MEMBER}
            ],
            invited_by=ws_admin,
        )

    assert changed is False
    assert invite.id == competing.id
    assert _invite_state(competing) == before


@pytest.mark.integration
@pytest.mark.api
def test_role_update_rewrites_an_expired_invite_so_a_resend_keeps_the_new_level(
    ws_admin_client, auth_client, user, organization, workspace
):
    """Below org Admin an expired invite is not live, so no check weighs it,
    but the role change rewrites it with the live ones. A resend afterwards
    brings it back at the level the change set, not the one it replaced."""
    invitee = User.objects.create_user(
        email="expired-role@example.com",
        password="pendingpassword123",
        name="Expired Role",
        organization=organization,
        invited_by=user,
        is_active=False,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=invitee,
        organization=organization,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        invited_by=user,
        is_active=False,
    )
    WorkspaceMembership._base_manager.create(
        workspace=workspace,
        user=invitee,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=org_row,
        invited_by=user,
        is_active=False,
    )
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=invitee.email,
        level=Level.VIEWER,
        workspace_access=access,
        invited_by=user,
    )
    OrganizationInvite.objects.filter(id=invite.id).update(
        created_at=timezone.now() - timedelta(days=30)
    )

    response = _role_update(
        ws_admin_client, invitee, OrganizationRoles.WORKSPACE_VIEWER, workspace
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    lowered = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}]
    invite.refresh_from_db()
    # Still pending, so a waiting membership keeps waiting on it.
    assert invite.status == InviteStatus.PENDING
    assert invite.workspace_access == lowered

    resend = auth_client.post(RESEND_URL, {"invite_id": str(invite.id)}, format="json")

    assert resend.status_code == status.HTTP_200_OK, resend.json()
    invite.refresh_from_db()
    assert not invite.is_expired
    assert invite.level == Level.VIEWER
    assert invite.workspace_access == lowered


@pytest.mark.integration
@pytest.mark.api
def test_a_cancelled_invites_link_stays_refused_after_a_reinvite(
    ws_admin, ws_admin_client, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    cancelled = _pending(organization, account.email)
    link = _accept_link(account, cancelled)
    response = ws_admin_client.delete(
        CANCEL_URL, {"invite_id": str(cancelled.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()

    with patch.object(address_invite, "enqueue_invite_delivery"):
        response = _post(ws_admin_client, "workspace_invite", workspace, account.email)
    assert response.status_code == status.HTTP_200_OK, response.json()
    reinvite = _pending(organization, account.email)
    assert reinvite.id != cancelled.id

    client = WorkspaceAwareAPIClient()
    assert client.get(link).status_code == status.HTTP_400_BAD_REQUEST
    response = client.post(link, ACCEPT_BODY, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    account.refresh_from_db()
    assert account.is_active is False
    reinvite.refresh_from_db()
    assert reinvite.status == InviteStatus.PENDING

    # The re-invite's own link is the one that works.
    response = client.post(_accept_link(account, reinvite), ACCEPT_BODY, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(organization) == Level.VIEWER


# =============================================================================
# The answer when an invite may not bring a removed member back
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_a_refused_readmit_says_the_invitation_is_no_longer_valid(
    ws_admin_client, organization, workspace, make_account
):
    """A removed member accepts an invite a workspace admin sent: nothing is
    written, the invite stays pending with the rows as they were, and the
    refusal asks for an admin. Asking again gets the same refusal."""
    former = make_account("former_member_here")
    _invited_by_ws_admin(ws_admin_client, workspace, former)
    invite = _pending(organization, former.email)
    before = _account_state(former)

    with pytest.raises(InviteReadmitRefused) as refused:
        invite.accept(former)

    assert str(refused.value) == (
        "This invitation is no longer valid. Ask an admin to send a new one."
    )
    assert str(refused.value) == READMIT_REFUSED_MESSAGE
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert _account_state(former) == before
    assert former.get_membership_level(organization) is None

    with pytest.raises(InviteReadmitRefused):
        invite.accept(former)
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert _account_state(former) == before


@pytest.mark.integration
@pytest.mark.api
def test_a_removed_members_link_records_nothing(
    ws_admin_client, organization, workspace, make_account
):
    """An active account removed here opens a link for an invite a workspace
    admin sent: sent to sign in, and no invite, password, row or token
    changes. Signing in is where that invite is refused."""
    former = make_account("former_member_here")
    _invited_by_ws_admin(ws_admin_client, workspace, former)
    invite = _pending(organization, former.email)
    before = _account_state(former)
    tokens = AuthToken.objects.filter(user=former).count()

    response = WorkspaceAwareAPIClient().post(
        _accept_link(former), ACCEPT_BODY, format="json"
    )

    _assert_sign_in_required(response)
    assert _account_state(former) == before
    assert AuthToken.objects.filter(user=former).count() == tokens
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING


@pytest.mark.integration
@pytest.mark.api
def test_an_active_accounts_link_records_nothing_on_get_or_post(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """An active account with a second factor opens another organization's
    bound link: GET and POST both send it to sign in. No accept, membership,
    password, session or token changes, and the link stays usable."""
    account, elsewhere, _session, link, _token = _active_with_invite_elsewhere(
        ws_admin_client,
        ws_admin,
        organization,
        workspace,
        other_org,
        other_owner,
        other_workspace,
        sent_emails,
    )
    _device, _uri, secret = create_totp_device(account)
    confirm_totp_device(account, pyotp.TOTP(secret).now())
    before = _account_state(account)
    tokens = sorted(
        AuthToken.objects.filter(user=account).values_list("id", "is_active")
    )
    client = WorkspaceAwareAPIClient()

    preview = client.get(link)
    response = client.post(
        link,
        {"new_password": "Other-Pass-9312!", "repeat_password": "Other-Pass-9312!"},
        format="json",
    )
    again = client.get(link)

    for answer in (preview, response, again):
        _assert_sign_in_required(answer)
    assert _account_state(account) == before
    assert tokens == sorted(
        AuthToken.objects.filter(user=account).values_list("id", "is_active")
    )
    _assert_not_accepted(account, elsewhere, other_org)


@pytest.mark.integration
@pytest.mark.api
def test_an_invite_link_session_cannot_accept_another_orgs_invite(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """Whoever opened this organization's link set the password and holds
    the session it returned. With the other organization's token, that
    session, or one refreshed from it, is refused."""
    account, elsewhere, link_session, _link, token = _active_with_invite_elsewhere(
        ws_admin_client,
        ws_admin,
        organization,
        workspace,
        other_org,
        other_owner,
        other_workspace,
        sent_emails,
    )
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        refreshed = WorkspaceAwareAPIClient().post(
            "/accounts/token/refresh/",
            {"refresh": link_session["refresh"]},
            format="json",
        )
    assert refreshed.status_code == status.HTTP_200_OK, refreshed.json()
    # The refresh carries the invite-link origin over, unchanged.
    for issued in (link_session["access"], refreshed.json()["access"]):
        assert _stored_origin(issued) == "invite_link"

    for access in (link_session["access"], refreshed.json()["access"]):
        _assert_refused_accept(_accept_with_token(access, token))

    _assert_not_accepted(account, elsewhere, other_org)


def _stored_origin(encrypted_token):
    """The ``auth_origin`` stored on the AuthToken row a token names."""
    from accounts.authentication import decrypt_message

    token_id = decrypt_message(encrypted_token)["id"]
    return AuthToken.objects.get(id=token_id).auth_origin


@pytest.mark.integration
@pytest.mark.api
def test_a_login_session_keeps_its_origin_and_is_not_taken_for_sso(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """A session from the login view stores "password", which nothing reads
    as an SSO session: it authenticates as usual. A refresh keeps the
    origin, so the refreshed session still accepts with the mailed token."""
    account, elsewhere, _session, _link, token = _active_with_invite_elsewhere(
        ws_admin_client,
        ws_admin,
        organization,
        workspace,
        other_org,
        other_owner,
        other_workspace,
        sent_emails,
    )
    session = _sign_in(account.email)
    assert _stored_origin(session["access"]) == "password"
    assert _stored_origin(session["refresh"]) == "password"
    client = WorkspaceAwareAPIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {session['access']}")
    assert client.get("/accounts/user-info/").status_code == status.HTTP_200_OK
    client.credentials()
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        refreshed = client.post(
            "/accounts/token/refresh/",
            {"refresh": session["refresh"]},
            format="json",
        )
    assert refreshed.status_code == status.HTTP_200_OK, refreshed.json()
    assert _stored_origin(refreshed.json()["access"]) == "password"

    response = _accept_with_token(refreshed.json()["access"], token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.ACCEPTED


@pytest.mark.integration
@pytest.mark.api
def test_creating_an_organization_does_not_widen_what_sign_in_accepts(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """The session the link returned creates an organization, which sets the
    account's home organization. Signing in still leaves the other
    organization's invite pending; its mailed link still needs a normal
    sign-in to accept."""
    account, elsewhere, link_session, _link, _token = _active_with_invite_elsewhere(
        ws_admin_client,
        ws_admin,
        organization,
        workspace,
        other_org,
        other_owner,
        other_workspace,
        sent_emails,
    )
    client = WorkspaceAwareAPIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {link_session['access']}")
    created = client.post(
        "/accounts/organizations/new/", {"name": "Own Org"}, format="json"
    )
    assert created.status_code in (
        status.HTTP_200_OK,
        status.HTTP_201_CREATED,
    ), created.json()
    account.refresh_from_db()
    assert account.organization_id is not None

    _idp_sign_in(account)
    _assert_not_accepted(account, elsewhere, other_org)

    # Its mail still carries the link bound to the invite, which records
    # nothing on its own.
    sent_emails.clear()
    send_invite_email(account.email, other_org, other_owner)
    [mail] = sent_emails
    assert mail[1] == "invite_user.html"
    uid, token = mail[2]["invite_link"].rstrip("/").split("/")[-2:]
    assert invite_accept_token_matches(account, elsewhere, token)
    _assert_sign_in_required(
        WorkspaceAwareAPIClient().get(f"/accounts/accept-invitation/{uid}/{token}/")
    )
    _assert_refused_accept(_accept_with_token(link_session["access"], token))
    _assert_not_accepted(account, elsewhere, other_org)

    response = _accept_with_token(_sign_in(account.email)["access"], token)
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(other_org) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_a_legacy_invitee_activated_by_link_signs_into_that_org_only(
    auth_client,
    user,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """An org Admin path creates the account with this organization as its
    home organization; it is activated through this organization's link.
    Signing in then accepts only this organization's invites, as for an
    account created with no home organization."""
    address = "legacy-path.invitee@example.com"
    response = _post(auth_client, "organization_invite", workspace, address)
    assert response.status_code == status.HTTP_200_OK, response.json()
    account = User.objects.get(email=address)
    assert account.organization_id == organization.id
    activated = WorkspaceAwareAPIClient().post(
        _accept_link(account), ACCEPT_BODY, format="json"
    )
    assert activated.status_code == status.HTTP_200_OK, activated.json()
    assert _stored_origin(activated.json()["access"]) == "invite_link"
    account.refresh_from_db()
    assert account.config[INVITED_TO_ORGANIZATION_KEY] == str(organization.id)
    elsewhere = _invite_elsewhere(
        other_org, other_workspace, other_owner, account.email
    )

    _idp_sign_in(account)
    _assert_not_accepted(account, elsewhere, other_org)

    sent_emails.clear()
    send_invite_email(account.email, other_org, other_owner)
    [mail] = sent_emails
    assert mail[1] == "invite_user.html"
    token = mail[2]["invite_link"].rstrip("/").split("/")[-1]
    _assert_refused_accept(_accept_with_token(activated.json()["access"], token))
    response = _accept_with_token(_sign_in(address)["access"], token)
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(other_org) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("path", ["sign_in", "cancel"])
def test_a_null_flag_invite_of_a_demoted_sender_turns_nothing_on_by_itself(
    path,
    org_admin,
    org_admin_client,
    auth_client,
    organization,
    workspace,
    make_account,
):
    """An Admin invite in flight from before the sender's rank was stored,
    whose sender is no Admin when the migration runs: it stays NULL. Signing
    in refuses it, as its sender is no Admin now either, and decides it
    False: the row the dual write left waiting on it, as nothing shows the
    account was ever a member here, stays inactive and the invite is
    cancelled. Only an org Admin or Owner turns that row on: the demoted
    sender's Reactivate is refused, the Owner's turns it on. Cancelled by an
    admin instead, its waiting row is kept, inactive, and the Owner's
    Reactivate is again the one way to turn it on without an accept."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=None)
    _change_rank(org_admin, organization, "demoted")
    _mark_pending_invites()
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is None

    if path == "sign_in":
        _idp_sign_in(account)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED
        assert invite.sent_by_org_admin is False
        row = OrganizationMembership._base_manager.get(
            user=account, organization=organization
        )
        assert (row.is_active, row.deleted) == (False, False)
        assert account.get_membership_level(organization) is None

        refused = org_admin_client.post(
            REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
        )
        assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
        row.refresh_from_db()
        assert (row.is_active, row.deleted) == (False, False)

        response = auth_client.post(
            REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert account.get_membership_level(organization) == Level.VIEWER
        return

    response = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    row = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None

    refused = org_admin_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()

    response = auth_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_a_normal_session_without_the_mailed_token_cannot_accept(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """A session from the normal login view with a wrong token is refused,
    and the mailed token does not work under another account's session."""
    account, elsewhere, _session, _link, token = _active_with_invite_elsewhere(
        ws_admin_client,
        ws_admin,
        organization,
        workspace,
        other_org,
        other_owner,
        other_workspace,
        sent_emails,
    )
    session = _sign_in(account.email)
    stranger = _sign_in(other_owner.email, "elsewherepassword123")

    for answer in (
        _accept_with_token(session["access"], "not-the-mailed-token"),
        _accept_with_token(session["access"], token + "0"),
        _accept_with_token(stranger["access"], token),
    ):
        _assert_refused_accept(answer)

    _assert_not_accepted(account, elsewhere, other_org)


@pytest.mark.integration
@pytest.mark.api
def test_a_normal_session_with_the_mailed_token_accepts_after_the_second_factor(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """With a second factor enrolled, a password-only session is refused;
    signing in by password and then the second factor, the mailed token
    accepts the other organization's invite."""
    account, elsewhere, _session, _link, token = _active_with_invite_elsewhere(
        ws_admin_client,
        ws_admin,
        organization,
        workspace,
        other_org,
        other_owner,
        other_workspace,
        sent_emails,
    )
    password_only = _sign_in(account.email)
    _device, _uri, secret = create_totp_device(account)
    confirm_totp_device(account, pyotp.TOTP(secret).now())

    _assert_refused_accept(_accept_with_token(password_only["access"], token))
    _assert_not_accepted(account, elsewhere, other_org)

    client = WorkspaceAwareAPIClient()
    challenge = client.post(
        "/accounts/token/",
        {"email": account.email, "password": NEW_PASSWORD},
        format="json",
    )
    assert challenge.status_code == status.HTTP_200_OK, challenge.json()
    assert challenge.json()["requires_two_factor"] is True
    verified = client.post(
        "/accounts/2fa/verify/totp/",
        {
            "challenge_token": challenge.json()["challenge_token"],
            "code": pyotp.TOTP(secret).now(),
        },
        format="json",
    )
    assert verified.status_code == status.HTTP_200_OK, verified.json()

    response = _accept_with_token(verified.json()["access"], token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.ACCEPTED
    assert elsewhere.accepted_by_id == account.id
    assert account.get_membership_level(other_org) == Level.VIEWER
    # Accepted once: the token answers for no pending invite any more.
    _assert_refused_accept(_accept_with_token(verified.json()["access"], token))


@pytest.mark.integration
@pytest.mark.api
def test_a_password_reset_ends_the_invite_link_session(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """The owner of the address, locked out by a password someone else set
    through the link, resets it by mail: every earlier session and token
    stops working, the link's included."""
    account, _elsewhere, link_session, _link, _token = _active_with_invite_elsewhere(
        ws_admin_client,
        ws_admin,
        organization,
        workspace,
        other_org,
        other_owner,
        other_workspace,
        sent_emails,
    )
    normal = _sign_in(account.email)
    client = WorkspaceAwareAPIClient()
    for access in (link_session["access"], normal["access"]):
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        assert client.get("/accounts/user-info/").status_code == status.HTTP_200_OK
    client.credentials()
    # The row and link as a reset request issues them: the row marked as a
    # reset row, the link's payload carrying the reset purpose.
    reset_row = AuthToken.objects.create(
        user=account,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        auth_origin=PASSWORD_RESET_ORIGIN,
    )
    reset_token = generate_encrypted_message(
        {
            "user_id": str(account.id),
            "id": str(reset_row.id),
            "purpose": PASSWORD_RESET_PURPOSE,
        }
    )
    uidb64 = urlsafe_base64_encode(force_bytes(account.pk))
    reset_password = "Reset-Pass-5531!"

    reset = client.post(
        f"/accounts/password-reset-confirm/{uidb64}/{reset_token}/",
        {"new_password": reset_password, "repeat_password": reset_password},
        format="json",
    )

    assert reset.status_code == status.HTTP_200_OK, reset.json()
    for access in (link_session["access"], normal["access"]):
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        assert client.get("/accounts/user-info/").status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
    client.credentials()
    with patch("accounts.views.user.verify_recaptcha", return_value=True):
        for refresh in (link_session["refresh"], normal["refresh"]):
            refreshed = client.post(
                "/accounts/token/refresh/", {"refresh": refresh}, format="json"
            )
            assert refreshed.status_code == status.HTTP_400_BAD_REQUEST
    assert not AuthToken.objects.filter(user=account, is_active=True).exists()


@pytest.mark.integration
@pytest.mark.api
def test_a_never_activated_account_activates_through_its_bound_link(
    ws_admin, ws_admin_client, organization, workspace
):
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )

    response = WorkspaceAwareAPIClient().post(
        _accept_link(account, _pending(organization, account.email)),
        ACCEPT_BODY,
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["access"]
    assert response.json()["refresh"]
    account.refresh_from_db()
    assert account.is_active is True
    assert account.check_password(NEW_PASSWORD)
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("path", ["sign_in", "cancel"])
def test_an_invite_with_no_stored_sender_rank_reads_its_senders_rank_now(
    path, org_admin_client, auth_client, organization, workspace, make_account
):
    """An invite with no stored sender rank, as an older process writes one
    during the rollout, from a sender who is an org Admin now. Signing in
    decides it once by the sender's rank then, by migration 0041's rule,
    stores that answer and accepts it. A cancel keeps the row waiting on it,
    inactive, as every exit from Pending does."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=None)

    if path == "sign_in":
        _idp_sign_in(account)
        invite.refresh_from_db()
        assert invite.status == InviteStatus.ACCEPTED
        assert invite.accepted_by_id == account.id
        assert invite.sent_by_org_admin is True
        assert account.get_membership_level(organization) == Level.VIEWER
        return

    response = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()

    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    assert invite.accepted_by_id is None
    assert account.get_membership_level(organization) is None
    row = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)


@pytest.mark.integration
@pytest.mark.api
def test_after_a_cancel_a_new_admin_invite_still_needs_the_accept(
    org_admin_client, auth_client, organization, workspace, make_account
):
    """An Admin invite in flight from before the sender's rank was stored is
    cancelled, then an org Admin invites the address again. The membership
    stays off until the account accepts the new invite."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=None)
    response = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()

    response = _post(org_admin_client, "organization_invite", workspace, account.email)

    assert response.status_code == status.HTTP_200_OK, response.json()
    renewed = _pending(organization, account.email)
    assert renewed.id != invite.id
    assert renewed.sent_by_org_admin is True
    assert account.get_membership_level(organization) is None
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=organization, is_active=True
    ).exists()

    _idp_sign_in(account)

    renewed.refresh_from_db()
    assert renewed.status == InviteStatus.ACCEPTED
    assert account.get_membership_level(organization) == Level.VIEWER


# =============================================================================
# Migration 0041: live pending invites whose sender is an org Admin now
# =============================================================================

BACKFILL_MIGRATION = (
    "accounts.migrations.0041_backfill_organizationinvite_sent_by_org_admin"
)


def _backfill_module():
    return importlib.import_module(BACKFILL_MIGRATION)


def _mark_pending_invites():
    # The migration takes its database alias from the schema editor.
    _backfill_module().mark_pending_invites_sent_by_org_admin(
        django_apps, SimpleNamespace(connection=connection)
    )


@pytest.mark.integration
@pytest.mark.api
def test_the_migration_marks_only_pending_invites_of_a_current_admin(
    org_admin, user, organization, workspace
):
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]

    def invite(address, sender, stored=None, age_days=0):
        row = OrganizationInvite.objects.create(
            organization=organization,
            target_email=address,
            level=Level.VIEWER,
            workspace_access=access,
            invited_by=sender,
            sent_by_org_admin=stored,
        )
        OrganizationInvite.objects.filter(id=row.id).update(
            created_at=timezone.now() - timedelta(days=age_days)
        )
        return row

    member = User.objects.create_user(
        email="member-sender@example.com",
        password="membersenderpassword123",
        name="Member Sender",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    by_admin = invite("by-admin@example.com", org_admin)
    by_owner = invite("by-owner@example.com", user)
    by_member = invite("by-member@example.com", member)
    expired = invite("expired@example.com", org_admin, age_days=30)
    no_sender = invite("no-sender@example.com", None)
    stored_false = invite("stored-false@example.com", org_admin, stored=False)

    _mark_pending_invites()
    _mark_pending_invites()

    def stored(row):
        row.refresh_from_db()
        return row.sent_by_org_admin

    assert stored(by_admin) is True
    assert stored(by_owner) is True
    assert stored(by_member) is None
    # Expired, though still pending: only invites still live are read.
    assert stored(expired) is None
    assert stored(no_sender) is None
    assert stored(stored_false) is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("change", ["unchanged", "demoted"])
def test_a_migrated_invite_is_accepted_only_when_its_sender_is_admin_now(
    change, org_admin, org_admin_client, organization, workspace, make_account
):
    """An Admin invite in flight with no stored rank: when its sender is an
    org Admin as the migration runs, signing in accepts it; when the sender
    has been demoted since, signing in refuses it and decides it False; the
    row the dual write left waiting on it, as nothing shows the account was
    ever a member here, stays inactive and the invite is cancelled."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=None)
    _change_rank(org_admin, organization, change)

    _mark_pending_invites()
    _idp_sign_in(account)

    invite.refresh_from_db()
    if change == "unchanged":
        assert invite.sent_by_org_admin is True
        assert invite.status == InviteStatus.ACCEPTED
        assert account.get_membership_level(organization) == Level.VIEWER
    else:
        assert invite.sent_by_org_admin is False
        assert invite.status == InviteStatus.CANCELLED
        assert account.get_membership_level(organization) is None
        row = OrganizationMembership._base_manager.get(
            user=account, organization=organization
        )
        assert (row.is_active, row.deleted) == (False, False)


# =============================================================================
# A clash creating the account on the members endpoint
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_an_account_clash_on_the_members_endpoint_names_nothing(auth_client, workspace):
    """The account insert hits the unique address: the answer is the usual
    refusal, naming neither the constraint nor the account."""
    address = _address("no_account")
    clash = IntegrityError(
        'duplicate key value violates unique constraint "accounts_user_email_key"'
    )

    with patch.object(User.objects, "create", side_effect=clash):
        response = _post(auth_client, "workspace_members", workspace, address)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
    body = json.dumps(response.json())
    assert get_error_message("CANNOT_INVITE_ADDRESS") in body
    assert "constraint" not in body.lower()
    assert "duplicate" not in body.lower()
    assert "accounts_user_email_key" not in body
    assert not User.objects.filter(email__iexact=address).exists()


# =============================================================================
# InviteCreate's org Admin path: the same invite again is a resend
# =============================================================================


def _admin_level_invite(organization, workspace, invited_by, address):
    """A live Admin-level invite the Owner sent three days ago."""
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.ADMIN,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=invited_by,
        sent_by_org_admin=True,
    )
    OrganizationInvite.objects.filter(id=invite.id).update(
        created_at=timezone.now() - timedelta(days=3)
    )
    invite.refresh_from_db()
    return invite


@pytest.mark.integration
@pytest.mark.api
def test_org_admin_reinvite_at_the_same_level_and_access_is_a_resend(
    org_admin_client, user, organization, workspace
):
    """An org Admin does not outrank a live Admin-level invite, but asking for
    it again at the same level and workspace access refreshes it."""
    address = _address("admin_sent")
    invite = _admin_level_invite(organization, workspace, user, address)
    sent_at = invite.created_at

    response = _post(
        org_admin_client,
        "organization_invite",
        workspace,
        address,
        org_level=Level.ADMIN,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    refreshed = _pending(organization, address)
    assert refreshed.id == invite.id
    assert refreshed.level == Level.ADMIN
    assert refreshed.workspace_access == [
        {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
    ]
    assert refreshed.created_at > sent_at
    assert not refreshed.is_expired


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "org_level, ws_level",
    [
        (Level.OWNER, Level.WORKSPACE_MEMBER),
        (Level.MEMBER, Level.WORKSPACE_MEMBER),
        (Level.ADMIN, Level.WORKSPACE_ADMIN),
    ],
    ids=["higher-level", "level-change", "raised-access"],
)
def test_org_admin_reinvite_that_changes_an_admin_invite_needs_to_outrank_it(
    org_level, ws_level, org_admin_client, user, organization, workspace
):
    """A higher level, any other level, or more workspace access is an
    overwrite, which an org Admin may not make on an Admin-level invite."""
    address = _address("admin_sent")
    invite = _admin_level_invite(organization, workspace, user, address)
    before = _invite_state(invite)
    rows_before = _rows_snapshot()

    response = _post(
        org_admin_client,
        "organization_invite",
        workspace,
        address,
        org_level=org_level,
        ws_level=ws_level,
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert _invite_state(invite) == before
    assert _rows_snapshot() == rows_before


def _post_access(client, address, org_level, workspace_access):
    return client.post(
        "/accounts/organization/invite/",
        {
            "emails": [address],
            "org_level": org_level,
            "workspace_access": workspace_access,
        },
        format="json",
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("asked", ["empty_list", "key_missing"])
def test_workspace_admin_org_invite_without_workspace_is_refused(
    asked, ws_admin_client, organization, sent_emails
):
    """Below org Admin an invite names a workspace: one with none would seat
    the invitee in the Default Workspace on first sign-in. An empty list and
    a missing key are both refused, and nothing is written or queued."""
    address = _address("no_account")
    body = {"emails": [address], "org_level": Level.VIEWER}
    if asked == "empty_list":
        body["workspace_access"] = []
    rows_before = _rows_snapshot()

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = ws_admin_client.post(
            "/accounts/organization/invite/", body, format="json"
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert get_error_message("INVITE_WS_ACCESS_FORBIDDEN") in str(response.json())
    assert not OrganizationInvite.objects.filter(
        organization=organization, target_email=address
    ).exists()
    enqueue.assert_not_called()
    assert sent_emails == []
    # Nothing the Default Workspace auto-join could later reach.
    assert not User.objects.filter(email__iexact=address).exists()
    assert not OrganizationMembership._base_manager.filter(
        user__email__iexact=address
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user__email__iexact=address
    ).exists()
    assert _rows_snapshot() == rows_before


@pytest.mark.integration
@pytest.mark.api
def test_org_admin_org_invite_without_workspace_still_succeeds(
    org_admin_client, organization
):
    """An org Admin may still invite with no workspace, as before."""
    address = _address("no_account")

    response = _post_access(org_admin_client, address, Level.VIEWER, [])

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["result"]["invited"] == [address]
    invite = _pending(organization, address)
    assert (invite.level, invite.workspace_access) == (Level.VIEWER, [])


@pytest.mark.integration
@pytest.mark.api
def test_invite_address_without_workspace_writes_and_queues_nothing(
    ws_admin, organization
):
    """The shared path below org Admin refuses an invite with no workspace
    (``check_pending_invite_grant``) before any write or queued delivery."""
    address = _address("no_account")
    rows_before = _rows_snapshot()

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        invite = address_invite.invite_address(
            email=address,
            organization=organization,
            workspace_access=[],
            invited_by=ws_admin,
        )

    assert invite is None
    assert not OrganizationInvite.objects.filter(
        organization=organization, target_email=address
    ).exists()
    enqueue.assert_not_called()
    assert _rows_snapshot() == rows_before


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("asked", ["no_workspace", "lower_level"])
def test_org_admin_resend_keeps_the_workspaces_of_an_admin_invite(
    asked, org_admin_client, user, organization, workspace
):
    """An org Admin does not outrank a live Admin-level invite. Asking for it
    again at the same level with fewer workspaces or lower levels refreshes
    it, and keeps the workspaces and levels it offers, on the invite and on
    the row waiting for its accept."""
    address = _address("admin_sent")
    invite = _admin_level_invite(organization, workspace, user, address)
    offered = invite.workspace_access
    sent_at = invite.created_at
    lower = {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}
    access = [] if asked == "no_workspace" else [lower]

    response = _post_access(org_admin_client, address, Level.ADMIN, access)

    assert response.status_code == status.HTTP_200_OK, response.json()
    refreshed = _pending(organization, address)
    assert refreshed.id == invite.id
    assert refreshed.workspace_access == offered
    assert refreshed.created_at > sent_at
    account = User.objects.get(email=address)
    waiting = WorkspaceMembership._base_manager.get(user=account, workspace=workspace)
    assert (waiting.is_active, waiting.level) == (False, Level.WORKSPACE_MEMBER)


@pytest.mark.integration
@pytest.mark.api
def test_owner_reinvite_sets_the_workspaces_of_an_admin_invite(
    auth_client, user, organization, workspace
):
    """The Owner outranks every invite: the same request sets the lower
    workspace level it asks for."""
    address = _address("admin_sent")
    invite = _admin_level_invite(organization, workspace, user, address)
    lower = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_VIEWER}]

    response = _post_access(auth_client, address, Level.ADMIN, lower)

    assert response.status_code == status.HTTP_200_OK, response.json()
    refreshed = _pending(organization, address)
    assert refreshed.id == invite.id
    assert refreshed.workspace_access == lower


# =============================================================================
# Signing in accepts the invites of the organization that created the account
# =============================================================================


def _invite_elsewhere(other_org, other_workspace, other_owner, address):
    return OrganizationInvite.objects.create(
        organization=other_org,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(other_workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=other_owner,
    )


@pytest.mark.integration
@pytest.mark.api
def test_without_mail_the_admin_link_activates_only_this_organizations_invite(
    monkeypatch,
    ws_admin,
    ws_admin_client,
    org_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
):
    """OSS with no mail server: the address never gets its email. An org Admin
    here copies the bound link from the member list; opening it activates the
    account into this organization only, and signing in leaves another
    organization's pending invite for the address pending."""
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: True)
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    here = _pending(organization, account.email)
    elsewhere = _invite_elsewhere(
        other_org, other_workspace, other_owner, account.email
    )

    link = _invite_rows(org_admin_client, workspace)[account.email]["invite_link"]
    assert build_invite_links([account.email], organization) == {account.email: link}
    uid, token = link.rstrip("/").split("/")[-2:]
    response = WorkspaceAwareAPIClient().post(
        f"/accounts/accept-invitation/{uid}/{token}/", ACCEPT_BODY, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    account.refresh_from_db()
    _idp_sign_in(account)
    assert account.is_active is True
    assert account.get_membership_level(organization) == Level.VIEWER
    assert account.get_membership_level(other_org) is None
    here.refresh_from_db()
    assert here.status == InviteStatus.ACCEPTED
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.PENDING


@pytest.mark.integration
@pytest.mark.api
def test_sign_in_accepts_invites_of_the_organization_that_created_the_account(
    ws_admin,
    ws_admin_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """An account created for this organization's invite is activated through
    another organization's link, sent to the address. Signing in then accepts
    this organization's live invite, as it does for any account."""
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    here = _pending(organization, account.email)
    _invite_elsewhere(other_org, other_workspace, other_owner, account.email)
    sent_emails.clear()
    address_invite.deliver_address_invite(
        str(other_org.id), account.email, str(other_owner.id), str(other_workspace.id)
    )
    [mail] = [args for args in sent_emails if args[1] == "invite_user.html"]
    uid, token = mail[2]["invite_link"].rstrip("/").split("/")[-2:]
    response = WorkspaceAwareAPIClient().post(
        f"/accounts/accept-invitation/{uid}/{token}/", ACCEPT_BODY, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    account.refresh_from_db()
    assert account.get_membership_level(organization) is None

    _idp_sign_in(account)

    here.refresh_from_db()
    assert here.status == InviteStatus.ACCEPTED
    assert here.accepted_by_id == account.id
    assert account.get_membership_level(organization) == Level.VIEWER
    assert account.get_membership_level(other_org) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_an_active_invite_created_account_gets_each_orgs_own_bound_link(
    ws_admin,
    ws_admin_client,
    user,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """A password sign-in accepts no invite, so every organization's mail to
    an active account, sent now or queued, carries the link bound to that
    organization's own invite, and no other's."""
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    User.objects.filter(pk=account.pk).update(is_active=True)
    _invite_elsewhere(other_org, other_workspace, other_owner, account.email)
    sent_emails.clear()

    send_invite_email(account.email, organization, user)
    address_invite.deliver_address_invite(
        str(organization.id), account.email, str(ws_admin.id), str(workspace.id)
    )
    send_invite_email(account.email, other_org, other_owner)
    address_invite.deliver_address_invite(
        str(other_org.id), account.email, str(other_owner.id), str(other_workspace.id)
    )

    [here_now, here_queued, elsewhere_now, elsewhere_queued] = sent_emails
    elsewhere = _pending(other_org, account.email)
    here = _pending(organization, account.email)
    for mail in (here_now, here_queued):
        assert mail[1] == "invite_user.html"
        token = mail[2]["invite_link"].rstrip("/").split("/")[-1]
        assert invite_accept_token_matches(account, here, token)
        assert not invite_accept_token_matches(account, elsewhere, token)
    for mail in (elsewhere_now, elsewhere_queued):
        assert mail[1] == "invite_user.html"
        token = mail[2]["invite_link"].rstrip("/").split("/")[-1]
        assert invite_accept_token_matches(account, elsewhere, token)
        assert not invite_accept_token_matches(account, here, token)


# =============================================================================
# The token accept: the sessions it refuses and each refusal's answer
# =============================================================================


@pytest.fixture
def mailed_elsewhere(
    ws_admin_client,
    ws_admin,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
    sent_emails,
):
    """``_active_with_invite_elsewhere``: the account, the other invite, the
    link session, the mailed link and its token."""
    return _active_with_invite_elsewhere(
        ws_admin_client,
        ws_admin,
        organization,
        workspace,
        other_org,
        other_owner,
        other_workspace,
        sent_emails,
    )


@pytest.mark.integration
@pytest.mark.api
def test_a_session_with_no_stored_origin_cannot_accept(mailed_elsewhere, other_org):
    """A session that stores no origin, as every session from before origins
    were stored, is refused with the mailed token: no sign-in is known."""
    account, elsewhere, _link_session, _link, token = mailed_elsewhere
    # Tokens issued with no origin, as before origins were stored.
    access = issue_tokens(account)["access"]
    assert _stored_origin(access) is None

    _assert_refused_accept(_accept_with_token(access, token))
    _assert_not_accepted(account, elsewhere, other_org)

    # The same token accepts under a session from the login view.
    response = _accept_with_token(_sign_in(account.email)["access"], token)
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(other_org) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_a_deactivated_account_cannot_accept_with_an_earlier_session(
    mailed_elsewhere, other_org
):
    account, elsewhere, _link_session, _link, token = mailed_elsewhere
    session = _sign_in(account.email)
    User.objects.filter(pk=account.pk).update(is_active=False)

    response = _accept_with_token(session["access"], token)

    assert response.status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    ), response.json()
    _assert_not_accepted(account, elsewhere, other_org)


def _accept_after_deactivation(account, access, token):
    """The token accept, with the account deactivated after the request
    authenticated and before the view locks the account row."""
    lock = User.objects.select_for_update

    def deactivate_then_lock(*args, **kwargs):
        User.objects.filter(pk=account.pk).update(is_active=False)
        return lock(*args, **kwargs)

    with patch.object(
        User.objects, "select_for_update", side_effect=deactivate_then_lock
    ):
        return _accept_with_token(access, token)


def _accept_with_invite_changed_at_the_lock(access, token, invite, changed):
    """The token accept, with ``invite`` changed after the view found it and
    before it locks the invite row."""
    lock = OrganizationInvite.objects.select_for_update

    def change_then_lock(*args, **kwargs):
        OrganizationInvite.objects.filter(id=invite.id).update(**changed)
        return lock(*args, **kwargs)

    with patch.object(
        OrganizationInvite.objects, "select_for_update", side_effect=change_then_lock
    ):
        return _accept_with_token(access, token)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "refusal",
    [
        "deactivated_after_sign_in",
        "invite_for_another_address",
        "expired",
        "cancelled",
        "expired_at_the_lock",
        "cancelled_at_the_lock",
        "accepted",
        "readmit_refused",
    ],
)
def test_every_refusal_of_the_token_accept_gets_the_same_answer(
    refusal, mailed_elsewhere, other_org, other_owner, other_workspace
):
    """Under a session from the login view, each refusal gets the whole
    answer a wrong token gets, and accepts nothing."""
    account, elsewhere, _link_session, _link, token = mailed_elsewhere
    session = _sign_in(account.email)
    wrong_token = _accept_with_token(session["access"], "not-the-mailed-token")
    _assert_refused_accept(wrong_token)
    expected_status = InviteStatus.PENDING

    if refusal == "deactivated_after_sign_in":
        response = _accept_after_deactivation(account, session["access"], token)
    elif refusal == "invite_for_another_address":
        # A token bound to an invite for another address, as if mailed there.
        theirs = _invite_elsewhere(
            other_org, other_workspace, other_owner, "someone.else@example.com"
        )
        their_token = make_invite_accept_token(account, theirs)
        response = _accept_with_token(session["access"], their_token)
        theirs.refresh_from_db()
        assert theirs.status == InviteStatus.PENDING
        assert theirs.accepted_by_id is None
    elif refusal == "accepted":
        first = _accept_with_token(session["access"], token)
        assert first.status_code == status.HTTP_200_OK, first.json()
        response = _accept_with_token(session["access"], token)
        expected_status = InviteStatus.ACCEPTED
    elif refusal == "readmit_refused":
        # Removed from the other organization: an invite no org Admin or
        # Owner sent does not bring the account back. Refused, not
        # cancelled: it stays pending, with the removed member's row.
        OrganizationInvite.objects.filter(id=elsewhere.id).update(
            sent_by_org_admin=False
        )
        removed = OrganizationMembership.no_workspace_objects.create(
            user=account,
            organization=other_org,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
        )
        response = _accept_with_token(session["access"], token)
        removed.refresh_from_db()
        assert (removed.is_active, removed.deleted) == (False, False)
    else:
        if refusal.startswith("expired"):
            changed = {"created_at": timezone.now() - timedelta(days=8)}
        else:
            changed = {"status": InviteStatus.CANCELLED}
            expected_status = InviteStatus.CANCELLED
        if refusal.endswith("at_the_lock"):
            response = _accept_with_invite_changed_at_the_lock(
                session["access"], token, elsewhere, changed
            )
        else:
            OrganizationInvite.objects.filter(id=elsewhere.id).update(**changed)
            response = _accept_with_token(session["access"], token)

    _assert_refused_accept(response)
    assert response.json() == wrong_token.json()
    elsewhere.refresh_from_db()
    assert elsewhere.status == expected_status
    if refusal != "accepted":
        assert elsewhere.accepted_by_id is None
        assert account.get_membership_level(other_org) is None


# =============================================================================
# revoke_unscoped_tokens: every login origin goes, SAML stays
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_revoke_unscoped_tokens_takes_every_login_origin_and_keeps_saml(user):
    """Old access tokens with no stored origin or one of the login origins
    are revoked and leave the token cache. SAML access tokens, newer ones
    and refresh tokens are kept."""
    old = timezone.now() - timedelta(days=2)

    def token(origin, auth_type=AuthTokenType.ACCESS.value, created_at=old):
        row = AuthToken.objects.create(
            user=user,
            auth_type=auth_type,
            is_active=True,
            last_used_at=timezone.now(),
            auth_origin=origin,
        )
        AuthToken.objects.filter(id=row.id).update(created_at=created_at)
        cache.set(f"access_token_{row.id}", {"token": "cached"}, timeout=60)
        return row

    revoked = [
        token(None),
        token(AUTH_ORIGIN_PASSWORD),
        token(AUTH_ORIGIN_PASSWORD_2FA),
        token(AUTH_ORIGIN_INVITE_LINK),
    ]
    kept = [
        token(AuthTokenOrigin.SAML),
        token(AUTH_ORIGIN_PASSWORD, created_at=timezone.now()),
        token(AUTH_ORIGIN_PASSWORD, auth_type=AuthTokenType.REFRESH.value),
    ]

    call_command(
        "revoke_unscoped_tokens",
        created_before=(timezone.now() - timedelta(hours=1)).isoformat(),
    )

    for row in revoked:
        row.refresh_from_db()
        assert row.is_active is False, row.auth_origin
        assert cache.get(f"access_token_{row.id}") is None
    for row in kept:
        row.refresh_from_db()
        assert row.is_active is True, (row.auth_origin, row.auth_type)


# =============================================================================
# waiting_rows never reads a row a member left here as waiting on the invite
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "case, waiting",
    [
        ("sent_below_admin", False),
        ("no_rank_legacy_member_here", False),
        ("no_rank_accepted_here_before", False),
        ("no_rank_accepted_here_by_address", False),
        ("sent_by_admin", True),
        ("sent_by_admin_legacy_member_here", False),
        ("sent_by_admin_accepted_here_before", False),
        ("no_rank", True),
    ],
)
def test_waiting_rows_never_reads_the_row_of_a_member_here(
    case, waiting, user, organization, workspace, make_account
):
    """An inactive row here is not read as waiting on the invite when the
    invite was sent below org Admin, or the account was a member here
    before, whatever the stored rank: its legacy organization, or an invite
    here it accepted (by account, or by address from before that was
    recorded). Otherwise an org Admin's invite, or one with no stored rank,
    reads it as waiting. Reading writes nothing: the row is never dropped."""
    account = make_account("active_elsewhere")
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
    row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=False,
    )
    if case.endswith("legacy_member_here"):
        User.objects.filter(pk=account.pk).update(organization=organization)
        account.refresh_from_db()
    elif "accepted_here" in case:
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=account.email,
            level=Level.VIEWER,
            workspace_access=access,
            invited_by=user,
            status=InviteStatus.ACCEPTED,
            accepted_by=account if case.endswith("before") else None,
        )
    rank: bool | None = None
    if case.startswith("sent_by_admin"):
        rank = True
    elif case == "sent_below_admin":
        rank = False
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=account.email,
        level=Level.VIEWER,
        workspace_access=access,
        invited_by=user,
        sent_by_org_admin=rank,
    )

    rows = invite.waiting_rows(account)

    assert (rows is not None and rows.filter(pk=row.pk).exists()) is waiting
    row.refresh_from_db()
    assert row.deleted is False
    assert row.is_active is False


# =============================================================================
# Migration 0041: which sender rows and which invites it reads
# =============================================================================


def _sender_here(address, organization, role, level, *, active=True, deleted=False):
    """An account with one organization row in ``organization``: ``level`` may
    be None, as on rows written before levels were stored."""
    sender = User.objects.create_user(
        email=address,
        password="senderpassword123",
        name="Sender",
        organization=organization,
        organization_role=role,
    )
    row = OrganizationMembership.no_workspace_objects.create(
        user=sender,
        organization=organization,
        role=role,
        level=Level.VIEWER,
        is_active=active,
    )
    # Set after the insert, so nothing fills a NULL level on save.
    OrganizationMembership._base_manager.filter(id=row.id).update(
        level=level, deleted=deleted
    )
    return sender


def _legacy_sender(address, organization, role):
    """An account tied to ``organization`` only by the legacy fields, with
    no organization row anywhere."""
    sender = User.objects.create_user(
        email=address,
        password="senderpassword123",
        name="Sender",
        organization=organization,
        organization_role=role,
    )
    assert not OrganizationMembership._base_manager.filter(user=sender).exists()
    return sender


@pytest.mark.integration
@pytest.mark.api
def test_the_migration_reads_only_a_live_admin_row_of_the_sender(
    org_admin, organization, workspace, other_org, other_owner
):
    """An invite with no stored rank is marked only when its sender's row
    in the invite's organization is active, not deleted and at Admin or
    higher; a legacy role string on a row with no level counts as its level.
    A sender with no row there is never marked: neither the legacy role on
    the account nor a row in another organization counts. Only pending
    invites that have not expired are read."""
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]

    def invite(
        address,
        sender,
        invite_status=InviteStatus.PENDING,
        age_days=0,
        org=organization,
    ):
        row = OrganizationInvite.objects.create(
            organization=org,
            target_email=address,
            level=Level.VIEWER,
            workspace_access=access,
            invited_by=sender,
            status=invite_status,
        )
        OrganizationInvite.objects.filter(id=row.id).update(
            created_at=timezone.now() - timedelta(days=age_days)
        )
        return row

    owner, admin, member = (
        OrganizationRoles.OWNER,
        OrganizationRoles.ADMIN,
        OrganizationRoles.MEMBER,
    )
    expected = {
        invite(
            "to-legacy-owner@example.com",
            _sender_here("legacy-owner@example.com", organization, owner, None),
        ): True,
        invite(
            "to-legacy-admin@example.com",
            _sender_here("legacy-admin@example.com", organization, admin, None),
        ): True,
        invite(
            "to-legacy-member@example.com",
            _sender_here("legacy-member@example.com", organization, member, None),
        ): None,
        invite(
            "to-inactive-admin@example.com",
            _sender_here(
                "inactive-admin@example.com",
                organization,
                admin,
                Level.ADMIN,
                active=False,
            ),
        ): None,
        invite(
            "to-deleted-admin@example.com",
            _sender_here(
                "deleted-admin@example.com",
                organization,
                admin,
                Level.ADMIN,
                deleted=True,
            ),
        ): None,
        invite(
            "to-admin-elsewhere@example.com",
            _sender_here("admin-elsewhere@example.com", other_org, admin, Level.ADMIN),
        ): None,
        # Read in the same batch, so the other organization's rows are read.
        invite("from-owner-elsewhere@example.com", other_owner, org=other_org): True,
        invite(
            "to-legacy-only-owner@example.com",
            _legacy_sender("legacy-only-owner@example.com", organization, owner),
        ): None,
        invite(
            "to-legacy-only-admin@example.com",
            _legacy_sender("legacy-only-admin@example.com", organization, admin),
        ): None,
        invite(
            "to-legacy-only-member@example.com",
            _legacy_sender("legacy-only-member@example.com", organization, member),
        ): None,
        invite(
            "to-legacy-admin-elsewhere@example.com",
            _legacy_sender("legacy-admin-elsewhere@example.com", other_org, admin),
        ): None,
        invite(
            "not-pending@example.com", org_admin, invite_status=InviteStatus.EXPIRED
        ): None,
        # Expired, though still pending and sent by an Admin here now.
        invite("eight-days@example.com", org_admin, age_days=8): None,
        invite("thirty-days@example.com", org_admin, age_days=30): None,
        invite("six-days@example.com", org_admin, age_days=6): True,
        invite(
            "old-legacy-only-admin@example.com",
            _legacy_sender("old-legacy-only-admin@example.com", organization, admin),
            age_days=30,
        ): None,
    }

    _mark_pending_invites()

    for row, stored in expected.items():
        row.refresh_from_db()
        assert row.sent_by_org_admin is stored, row.target_email


@pytest.mark.integration
@pytest.mark.api
def test_the_migration_reads_every_batch(
    monkeypatch, org_admin, organization, workspace
):
    """Invites are read a few at a time in id order: every batch is read,
    and the invites a batch leaves NULL do not stop the next one."""
    monkeypatch.setattr(_backfill_module(), "BATCH_SIZE", 2)
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
    member = _legacy_sender(
        "batch-member@example.com", organization, OrganizationRoles.MEMBER
    )
    rows = [
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=f"batch-{index}@example.com",
            level=Level.VIEWER,
            workspace_access=access,
            invited_by=member if index % 2 else org_admin,
        )
        for index in range(7)
    ]

    _mark_pending_invites()

    for index, row in enumerate(rows):
        row.refresh_from_db()
        assert row.sent_by_org_admin is (None if index % 2 else True), index


def test_the_column_and_the_backfill_are_separate_migrations():
    """0040 adds the column only, atomic, with the lock wait bounded first
    (SET LOCAL holds only inside its transaction) and again before the
    column is dropped on reverse. 0041 is the backfill alone, not atomic, so
    each batch commits on its own and no lock of 0040's is held while it
    runs."""
    from django.db import migrations

    column = importlib.import_module(
        "accounts.migrations.0040_organizationinvite_sent_by_org_admin"
    )
    backfill = _backfill_module()

    assert column.Migration.atomic is True
    assert [type(op) for op in column.Migration.operations] == [
        migrations.RunSQL,
        migrations.AddField,
        migrations.RunSQL,
    ]
    bound_first, add_field, bound_on_reverse = column.Migration.operations
    assert bound_first.sql == "SET LOCAL lock_timeout = '5s'"
    assert bound_first.reverse_sql == migrations.RunSQL.noop
    assert bound_on_reverse.sql == migrations.RunSQL.noop
    assert bound_on_reverse.reverse_sql == "SET LOCAL lock_timeout = '5s'"
    assert add_field.name == "sent_by_org_admin"
    assert add_field.field.null is True
    assert add_field.field.default is None

    assert backfill.Migration.atomic is False
    assert backfill.Migration.dependencies == [
        ("accounts", "0040_organizationinvite_sent_by_org_admin")
    ]
    [run] = backfill.Migration.operations
    assert type(run) is migrations.RunPython
    assert run.code is backfill.mark_pending_invites_sent_by_org_admin
    assert run.reverse_code is migrations.RunPython.noop
    assert backfill.BATCH_SIZE == 500


def _org_admin_invites(organization, workspace, sender, count):
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
    rows = [
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=f"resume-{index}@example.com",
            level=Level.VIEWER,
            workspace_access=access,
            invited_by=sender,
        )
        for index in range(count)
    ]
    # The order the migration reads them in.
    return sorted(rows, key=lambda row: row.id)


@pytest.mark.integration
@pytest.mark.api
def test_a_failed_backfill_keeps_its_committed_batches_and_a_rerun_finishes(
    monkeypatch, org_admin, organization, workspace
):
    """Each batch is its own transaction. When the run stops in a later
    batch, the batches before it stay marked and the rest stay NULL. A
    rerun reads only the invites still unmarked and finishes; one more run
    reads none and changes nothing. (The test's own transaction wraps the
    calls; that the batches commit on a real run is the migration's
    ``atomic = False``, pinned below.)"""
    module = _backfill_module()
    monkeypatch.setattr(module, "BATCH_SIZE", 2)
    rows = _org_admin_invites(organization, workspace, org_admin, 5)
    real_marked = module._marked
    calls = []

    def stop_in_the_second_batch(apps, alias, batch):
        calls.append(batch)
        if len(calls) == 2:
            raise RuntimeError("the migration process was stopped")
        return real_marked(apps, alias, batch)

    def stored():
        return [
            OrganizationInvite.objects.get(id=row.id).sent_by_org_admin for row in rows
        ]

    monkeypatch.setattr(module, "_marked", stop_in_the_second_batch)
    with pytest.raises(RuntimeError):
        _mark_pending_invites()

    assert stored() == [True, True, None, None, None]

    def counted(apps, alias, batch):
        calls.append(batch)
        return real_marked(apps, alias, batch)

    calls.clear()
    monkeypatch.setattr(module, "_marked", counted)
    _mark_pending_invites()

    # Three invites left: two batches, not the three a first run reads.
    assert len(calls) == 2
    assert stored() == [True] * 5

    calls.clear()
    _mark_pending_invites()

    assert calls == []
    assert stored() == [True] * 5


@pytest.mark.integration
@pytest.mark.api
def test_invites_written_while_the_backfill_runs_keep_their_write_time_value(
    monkeypatch,
    org_admin,
    org_admin_client,
    auth_client,
    organization,
    workspace,
    make_account,
):
    """Code deployed with 0040 stores the sender's rank when it writes an
    invite, so one written while 0041 runs has its value already, and the
    backfill leaves it as it is: an org Admin's new invite is True; one
    created on the path for callers below org Admin, which writes no
    membership, is False, though its sender is an org Admin now; an expired
    invite with none stored that the Owner resends is True, though its
    sender is a Member. A stored value is read as stored; only an invite
    still NULL is decided at accept by the sender's rank then, once, and
    that answer is stored."""
    module = _backfill_module()
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
    already_there = OrganizationInvite.objects.create(
        organization=organization,
        target_email="already-there@example.com",
        level=Level.VIEWER,
        workspace_access=access,
        invited_by=org_admin,
    )
    member = _sender_here(
        "resend-member@example.com",
        organization,
        OrganizationRoles.MEMBER,
        Level.MEMBER,
    )
    expired = OrganizationInvite.objects.create(
        organization=organization,
        target_email="expired-resent@example.com",
        level=Level.VIEWER,
        workspace_access=access,
        invited_by=member,
    )
    OrganizationInvite.objects.filter(id=expired.id).update(
        created_at=timezone.now() - timedelta(days=30)
    )
    real_marked = module._marked
    written = {}

    def write_during_the_run(apps, alias, batch):
        if not written:
            _account, written["by_admin"] = _invited_by_org_admin(
                org_admin_client, organization, workspace, make_account
            )
            written["below_admin"], _changed = address_invite.upsert_pending_invite(
                organization=organization,
                email="below-admin-path@example.com",
                workspace_access=access,
                invited_by=org_admin,
            )
            response = auth_client.post(
                RESEND_URL, {"invite_id": str(expired.id)}, format="json"
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
            for invite in (written["by_admin"], written["below_admin"], expired):
                invite.refresh_from_db()
            assert written["by_admin"].sent_by_org_admin is True
            assert written["below_admin"].sent_by_org_admin is False
            assert expired.sent_by_org_admin is True
        return real_marked(apps, alias, batch)

    monkeypatch.setattr(module, "_marked", write_during_the_run)
    _mark_pending_invites()

    assert written
    for invite in (
        already_there,
        written["by_admin"],
        written["below_admin"],
        expired,
    ):
        invite.refresh_from_db()
    assert already_there.sent_by_org_admin is True
    assert written["by_admin"].sent_by_org_admin is True
    assert written["below_admin"].sent_by_org_admin is False
    assert expired.sent_by_org_admin is True
    assert not expired.is_expired


# =============================================================================
# A resend below org Admin may not keep alive an undecided or readmit invite
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("stored", [None, False])
def test_a_resend_below_org_admin_is_refused_and_an_org_admins_is_stored(
    stored,
    org_admin,
    ws_admin_client,
    org_admin_client,
    auth_client,
    organization,
    workspace,
    make_account,
):
    """An Admin invite in flight, from a sender demoted since, to an account
    with an inactive row here: none stored (0041 left it NULL), or False,
    whose accept would be a readmit. A Workspace Admin's resend is refused
    with its own answer, before any write: the stored value and the expiry
    stay as they are, and nothing is queued. The Owner's resend stores it as
    an org Admin's and brings it back, and signing in accepts it."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    OrganizationInvite.objects.filter(id=invite.id).update(
        sent_by_org_admin=stored, created_at=timezone.now() - timedelta(days=3)
    )
    _change_rank(org_admin, organization, "demoted")
    invite.refresh_from_db()
    sent_at = invite.created_at

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        refused = ws_admin_client.post(
            RESEND_URL, {"invite_id": str(invite.id)}, format="json"
        )

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    assert refused.json()["message"] == RESEND_REFUSED_MESSAGE
    assert not enqueue.called
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is stored
    assert invite.created_at == sent_at
    assert invite.status == InviteStatus.PENDING

    response = auth_client.post(
        RESEND_URL, {"invite_id": str(invite.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is True
    assert invite.created_at > sent_at

    _idp_sign_in(account)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is True
    assert invite.status == InviteStatus.ACCEPTED
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "case, refused",
    [
        ("former_member_here", True),
        ("active_elsewhere", False),
        ("no_account", False),
    ],
)
def test_a_workspace_admin_resends_their_invite_unless_it_would_readmit(
    case, refused, ws_admin_client, organization, workspace, make_account
):
    """A Workspace Admin's own invite, stored False. To a member removed
    here, accepting it would be a readmit: their resend is refused with its
    own answer, and the stored value and the expiry stay as they are. To a
    new person it is an ordinary resend: queued, and the expiry reset."""
    make_account(case)
    address = _address(case)
    with patch.object(address_invite, "enqueue_invite_delivery"):
        response = _post(ws_admin_client, "workspace_invite", workspace, address)
    assert response.status_code == status.HTTP_200_OK, response.json()
    invite = _pending(organization, address)
    assert invite.sent_by_org_admin is False
    OrganizationInvite.objects.filter(id=invite.id).update(
        created_at=timezone.now() - timedelta(days=3)
    )
    invite.refresh_from_db()
    sent_at = invite.created_at

    with patch.object(address_invite, "enqueue_invite_delivery") as enqueue:
        response = ws_admin_client.post(
            RESEND_URL, {"invite_id": str(invite.id)}, format="json"
        )

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    if refused:
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert response.json()["message"] == RESEND_REFUSED_MESSAGE
        assert not enqueue.called
        assert invite.created_at == sent_at
    else:
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert enqueue.call_count == 1
        assert invite.created_at > sent_at


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "case, refused",
    [
        ("none_stored", True),
        ("false_readmit", True),
        ("false_new_address", False),
    ],
)
def test_the_other_resend_paths_follow_the_same_rule(
    case, refused, user, ws_admin, organization, workspace, make_account
):
    """The resend paths that bring an invite back through
    ``refresh_pending_invite_expiration``. Below org Admin, or with no
    resender named, an invite with no stored rank, or one stored False whose
    accept would be a readmit, is left exactly as it is, its expiry
    included; one stored False to a new address is brought back as it is.
    An org Admin's resend stores it as theirs and resets the expiry."""
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
    if case == "false_readmit":
        address = make_account("former_member_here").email
    else:
        address = "legacy-resend@example.com"
    stored = None if case == "none_stored" else False
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=access,
        invited_by=ws_admin,
        sent_by_org_admin=stored,
    )

    for resent_by in (None, ws_admin):
        OrganizationInvite.objects.filter(id=invite.id).update(
            created_at=timezone.now() - timedelta(days=3)
        )
        invite.refresh_from_db()
        sent_at = invite.created_at
        refresh_pending_invite_expiration(organization, address, resent_by=resent_by)
        invite.refresh_from_db()
        assert invite.sent_by_org_admin is stored
        assert (invite.created_at == sent_at) is refused

    refresh_pending_invite_expiration(organization, address, resent_by=user)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is True
    assert invite.created_at > sent_at


def _never_activated_invitee(auth_client, organization, workspace, address):
    """An account the Owner's invite created and that never signed in, with
    that invite pending."""
    response = _post(auth_client, "organization_invite", workspace, address)
    assert response.status_code == status.HTTP_200_OK, response.json()
    account = User.objects.get(email=address)
    assert account.is_active is False
    return account, _pending(organization, address)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["bulk", "per_user"])
@pytest.mark.parametrize("stored", [None, False])
def test_the_legacy_resend_endpoints_name_the_resender(
    endpoint,
    stored,
    monkeypatch,
    auth_client,
    ws_admin_client,
    organization,
    workspace,
):
    """The bulk resend (``resend_invitation_emails``) and the per-user
    resend (``ResendInviteAPIView``) pass the account resending as
    ``resent_by``. Below org Admin the endpoint refuses before it reaches
    the invite: the stored value and the expiry stay as they are. The
    Owner's resend stores the invite as an org Admin's and resets its
    expiry."""
    monkeypatch.setattr("accounts.views.signup.email_helper", lambda *a, **k: None)
    account, invite = _never_activated_invitee(
        auth_client, organization, workspace, "legacy-path.resend@example.com"
    )
    OrganizationInvite.objects.filter(id=invite.id).update(
        sent_by_org_admin=stored, created_at=timezone.now() - timedelta(days=3)
    )
    invite.refresh_from_db()
    sent_at = invite.created_at

    def resend(client):
        if endpoint == "bulk":
            return client.post(
                "/accounts/resend-invitation-emails/",
                {"user_ids": [str(account.id)]},
                format="json",
            )
        return client.post(
            "/accounts/user/resend-invite/", {"user_id": str(account.id)}, format="json"
        )

    refused = resend(ws_admin_client)

    assert refused.status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    ), refused.json()
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is stored
    assert invite.created_at == sent_at

    response = resend(auth_client)

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is True
    assert invite.created_at > sent_at


# =============================================================================
# An invite with no stored rank: decided once at the accept, then stamped
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_the_accept_decides_a_null_invite_as_the_migration_marks_it(
    organization, workspace, other_org
):
    """For each sender state, two invites with no stored rank. The accept
    decides one (``counts_as_sent_by_org_admin``) and stores its answer, True
    or False; migration 0041 then stores True on the other exactly when the
    accept's answer is True, and nothing otherwise. A workspace role string
    on a row with no level, and the stored pair (8, "workspace_admin"), are
    below Admin for both."""
    access = [{"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}]
    admin, owner, member = (
        OrganizationRoles.ADMIN,
        OrganizationRoles.OWNER,
        OrganizationRoles.MEMBER,
    )

    def null_level(address, role):
        # A row with no level and this legacy role string.
        sender = _sender_here(address, organization, member, None)
        OrganizationMembership._base_manager.filter(user=sender).update(role=role)
        return sender

    cases: dict[str, tuple[User, bool]] = {
        "active_admin_row": (
            _sender_here("rank-admin@example.com", organization, admin, Level.ADMIN),
            True,
        ),
        "active_owner_row": (
            _sender_here("rank-owner@example.com", organization, owner, Level.OWNER),
            True,
        ),
        "null_level_admin": (null_level("rank-null-admin@example.com", "Admin"), True),
        "null_level_workspace_admin": (
            null_level("rank-null-ws-admin@example.com", "workspace_admin"),
            False,
        ),
        "null_level_workspace_admin_label": (
            null_level("rank-null-ws-label@example.com", "Workspace Admin"),
            False,
        ),
        "stored_workspace_admin_pair": (
            _sender_here(
                "rank-pair@example.com",
                organization,
                OrganizationRoles.WORKSPACE_ADMIN,
                Level.ADMIN,
            ),
            False,
        ),
        "workspace_admin_label_at_admin": (
            _sender_here(
                "rank-label-8@example.com", organization, "Workspace Admin", Level.ADMIN
            ),
            True,
        ),
        "null_level_member": (
            null_level("rank-null-member@example.com", "Member"),
            False,
        ),
        "inactive_admin_row": (
            _sender_here(
                "rank-inactive@example.com",
                organization,
                admin,
                Level.ADMIN,
                active=False,
            ),
            False,
        ),
        "deleted_admin_row": (
            _sender_here(
                "rank-deleted@example.com",
                organization,
                admin,
                Level.ADMIN,
                deleted=True,
            ),
            False,
        ),
        "admin_row_in_another_org": (
            _sender_here("rank-elsewhere@example.com", other_org, admin, Level.ADMIN),
            False,
        ),
        "no_row": (
            _legacy_sender("rank-no-row@example.com", organization, admin),
            False,
        ),
    }

    def invites(twin: str) -> dict[str, OrganizationInvite]:
        return {
            case: OrganizationInvite.objects.create(
                organization=organization,
                target_email=f"{twin}-{case.replace('_', '-')}@example.com",
                level=Level.VIEWER,
                workspace_access=access,
                invited_by=sender,
            )
            for case, (sender, _expected) in cases.items()
        }

    by_accept = invites("accept")
    by_migration = invites("migration")

    # The accept first: its twin then has a stored value, which 0041 skips.
    decided: dict[str, bool] = {
        case: invite.counts_as_sent_by_org_admin() for case, invite in by_accept.items()
    }
    _mark_pending_invites()

    for case, (_sender, expected) in cases.items():
        assert decided[case] is expected, case
        stamped = by_accept[case]
        stamped.refresh_from_db()
        assert stamped.sent_by_org_admin is expected, case
        marked = by_migration[case]
        marked.refresh_from_db()
        assert marked.sent_by_org_admin is (True if expected else None), case


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("change", ["unchanged", "demoted"])
def test_a_null_invite_written_after_the_migration_is_decided_at_sign_in(
    change, org_admin, org_admin_client, organization, workspace, make_account
):
    """An org Admin's invite that an older process writes after 0041 ran
    stores no rank, and the migration never reads it. Signing in decides it
    once, by the sender's rank then, and stores that answer. An org Admin's
    is accepted and stored True. One whose sender is no org Admin then is
    refused and stored False; the row the dual write left waiting on it, as
    nothing shows the account was ever a member here, stays inactive and
    the invite is cancelled. The next sign-in has no invite to accept: no
    membership is turned on, and the stored False stays."""
    _mark_pending_invites()
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    # As an older process writes it: no rank stored.
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=None)
    _change_rank(org_admin, organization, change)

    _idp_sign_in(account)

    invite.refresh_from_db()
    if change == "unchanged":
        assert invite.status == InviteStatus.ACCEPTED
        assert invite.accepted_by_id == account.id
        assert invite.sent_by_org_admin is True
        assert account.get_membership_level(organization) == Level.VIEWER
        return

    assert invite.status == InviteStatus.CANCELLED
    assert invite.accepted_by_id is None
    assert invite.sent_by_org_admin is False
    row = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None

    _idp_sign_in(account)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    assert invite.status == InviteStatus.CANCELLED
    assert invite.accepted_by_id is None
    assert account.get_membership_level(organization) is None
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("stored", [True, False])
def test_a_stored_rank_is_read_as_stored_and_never_changed(
    stored, org_admin, organization, workspace, make_account
):
    """A stored True or False is what the accept reads, whatever the
    sender's rank now, and neither the accept nor the migration changes it.
    True from a sender demoted since still brings a removed member back;
    False from a sender who is an org Admin now still does not, and leaves
    the invite pending."""
    former = make_account("former_member_here")
    if stored:
        _change_rank(org_admin, organization, "demoted")
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=former.email,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=org_admin,
        sent_by_org_admin=stored,
    )

    _mark_pending_invites()
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is stored
    assert invite.counts_as_sent_by_org_admin() is stored

    if stored:
        invite.accept(former)
    else:
        with pytest.raises(InviteReadmitRefused):
            invite.accept(former)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is stored
    if stored:
        assert invite.status == InviteStatus.ACCEPTED
        assert former.get_membership_level(organization) == Level.VIEWER
    else:
        assert invite.status == InviteStatus.PENDING
        assert former.get_membership_level(organization) is None


def _invite_from(sender, organization, workspace, address):
    """A pending invite to ``address`` from ``sender`` with no stored rank, as
    one sent before the rank was recorded or by an older process."""
    return OrganizationInvite.objects.create(
        organization=organization,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=sender,
    )


@pytest.mark.integration
@pytest.mark.api
def test_a_refused_null_invite_stays_refused_after_the_sender_is_promoted(
    ws_admin, organization, workspace, make_account
):
    """A Workspace Admin's invite with no stored rank to a member removed
    here. The first sign-in refuses it and stores False. The sender is
    promoted to org Admin since, and that no longer counts: the next sign-in
    and a direct accept are refused the same way, the stored False stays,
    and the removed member stays off."""
    former = make_account("former_member_here")
    invite = _invite_from(ws_admin, organization, workspace, former.email)

    _idp_sign_in(former)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    assert invite.status == InviteStatus.PENDING

    _change_rank(ws_admin, organization, "promoted")
    _idp_sign_in(former)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    assert invite.status == InviteStatus.PENDING
    assert invite.accepted_by_id is None
    assert former.get_membership_level(organization) is None
    with pytest.raises(InviteReadmitRefused):
        OrganizationInvite.objects.get(id=invite.id).accept(former)
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    assert former.get_membership_level(organization) is None


@pytest.mark.integration
@pytest.mark.api
def test_an_admitted_null_invite_stays_admitted_after_the_sender_is_demoted(
    org_admin, organization, workspace, make_account
):
    """An org Admin's invite with no stored rank to a member removed here.
    Its first evaluation counts it as an org Admin's and stores True. The
    sender is demoted since, and that no longer counts: a later evaluation
    reads True, and signing in brings the member back."""
    former = make_account("former_member_here")
    invite = _invite_from(org_admin, organization, workspace, former.email)

    assert invite.readmit_refused(former) is False

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is True

    _change_rank(org_admin, organization, "demoted")
    assert OrganizationInvite.objects.get(id=invite.id).readmit_refused(former) is False
    _idp_sign_in(former)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is True
    assert invite.status == InviteStatus.ACCEPTED
    assert invite.accepted_by_id == former.id
    assert former.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("first", ["admitted", "refused"])
def test_two_first_evaluations_of_a_null_invite_store_one_answer(
    first, ws_admin, organization, workspace, make_account
):
    """Two copies of an invite with no stored rank, both read before either
    decides it, as two sign-ins at once. The first decides it under the
    invite row lock and stores its answer. The sender's rank then changes,
    and the second, still holding no value, takes the lock, reads the
    stored answer and returns it: it writes nothing, and the first answer
    stands."""
    former = make_account("former_member_here")
    admitted = first == "admitted"
    if admitted:
        _change_rank(ws_admin, organization, "promoted")
    invite = _invite_from(ws_admin, organization, workspace, former.email)
    one = OrganizationInvite.objects.get(id=invite.id)
    two = OrganizationInvite.objects.get(id=invite.id)
    assert (one.sent_by_org_admin, two.sent_by_org_admin) == (None, None)

    with CaptureQueriesContext(connection) as first_queries:
        assert one.counts_as_sent_by_org_admin() is admitted

    # The first stores its answer one way: only while none is stored.
    [stamp] = [
        query["sql"]
        for query in first_queries.captured_queries
        if query["sql"].lstrip().upper().startswith("UPDATE")
    ]
    assert "accounts_organization_invite" in stamp
    assert "IS NULL" in stamp.upper(), stamp
    _change_rank(ws_admin, organization, "demoted" if admitted else "promoted")
    with CaptureQueriesContext(connection) as queries:
        assert two.counts_as_sent_by_org_admin() is admitted

    statements: list[str] = [query["sql"] for query in queries.captured_queries]
    assert any(
        "accounts_organization_invite" in sql and "FOR UPDATE" in sql
        for sql in statements
    ), statements
    assert not any(sql.lstrip().upper().startswith("UPDATE") for sql in statements), (
        statements
    )
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is admitted
    assert two.sent_by_org_admin is admitted


@pytest.mark.integration
@pytest.mark.api
def test_the_first_decision_locks_the_account_before_the_invite(
    ws_admin, organization, workspace, make_account
):
    """Deciding an invite with no stored rank for an accept takes the
    account row lock first and the invite row lock after it, the order a
    path that changes an account and its memberships takes
    (``User.lock_row``)."""
    former = make_account("former_member_here")
    invite = _invite_from(ws_admin, organization, workspace, former.email)

    with CaptureQueriesContext(connection) as queries:
        assert invite.readmit_refused(former) is True

    statements: list[str] = [query["sql"] for query in queries.captured_queries]
    account_table = f'"{User._meta.db_table}"'
    invite_table = f'"{OrganizationInvite._meta.db_table}"'
    account_locks: list[int] = [
        index
        for index, sql in enumerate(statements)
        if account_table in sql and "FOR NO KEY UPDATE" in sql
    ]
    invite_locks: list[int] = [
        index
        for index, sql in enumerate(statements)
        if invite_table in sql and "FOR UPDATE" in sql
    ]
    assert account_locks, statements
    assert invite_locks, statements
    assert account_locks[0] < invite_locks[0], statements
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    assert invite.status == InviteStatus.PENDING


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("level", [Level.ADMIN, None], ids=["stored_8", "no_level"])
def test_a_workspace_admin_role_row_never_counts_as_an_org_admin_sender(
    level, ws_admin, organization, workspace, make_account
):
    """A sender whose row here holds the role "workspace_admin", at the
    level 8 an older data migration stored or with no level, reads as a
    Member (``level_or_legacy``). Migration 0041 does not mark its invite;
    the accept decides it False and stores that; and it never brings a
    removed member back, by sign-in or by a direct accept."""
    OrganizationMembership._base_manager.filter(
        user=ws_admin, organization=organization
    ).update(role=OrganizationRoles.WORKSPACE_ADMIN, level=level)
    former = make_account("former_member_here")
    invite = _invite_from(ws_admin, organization, workspace, former.email)

    _mark_pending_invites()

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is None

    _idp_sign_in(former)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    assert invite.status == InviteStatus.PENDING
    assert former.get_membership_level(organization) is None
    with pytest.raises(InviteReadmitRefused):
        invite.accept(former)
    assert former.get_membership_level(organization) is None


# Every (level, role) shape an organization row may hold: the levels stored,
# none, and each role string, the legacy display labels and an unknown one.
_RANK_LEVELS: list[int | None] = [
    None,
    Level.VIEWER,
    Level.MEMBER,
    Level.ADMIN,
    Level.OWNER,
]
_OTHER_ROLES: list[str] = [
    "Workspace Admin",
    "Workspace Member",
    "Workspace Viewer",
    "Billing",
]
_RANK_ROLES: list[str] = [role.value for role in OrganizationRoles] + _OTHER_ROLES


@pytest.mark.integration
@pytest.mark.api
def test_the_sender_rank_rule_reads_every_row_as_org_admin_q_does(
    organization, workspace
):
    """``invite_sender_rank`` copies the organization-scope reading of a
    membership row, with its constants, rather than importing it. For every
    (level, role) shape it gives the level ``level_or_legacy`` gives, and
    counts a sender exactly when ``org_admin_q`` matches the sender's row."""
    from accounts.models.organization_membership import org_admin_q
    from accounts.services import invite_sender_rank

    shapes: list[tuple[int | None, str]] = [
        (level, role) for level in _RANK_LEVELS for role in _RANK_ROLES
    ]
    senders: dict[tuple[int | None, str], User] = {}
    invites: dict[tuple[int | None, str], OrganizationInvite] = {}
    for index, (level, role) in enumerate(shapes):
        sender = _sender_here(f"shape-{index}@example.com", organization, role, level)
        senders[(level, role)] = sender
        invites[(level, role)] = _invite_from(
            sender, organization, workspace, f"to-shape-{index}@example.com"
        )

    rows: QuerySet = OrganizationMembership._base_manager.filter(
        organization=organization, user__in=list(senders.values())
    )
    matched: set = set(rows.filter(org_admin_q()).values_list("user_id", flat=True))
    counted: set = invite_sender_rank.sent_by_org_admin_ids(
        OrganizationMembership._base_manager.all(),
        [
            (row.pk, row.status, row.invited_by_id, row.organization_id)
            for row in invites.values()
        ],
    )

    assert len(rows) == len(shapes)
    for shape, sender in senders.items():
        row = rows.get(user=sender)
        assert (row.level, row.role) == shape
        read = invite_sender_rank.membership_level(row.level, row.role)
        assert read == row.level_or_legacy, shape
        assert (sender.id in matched) is (invites[shape].pk in counted), shape
    assert invite_sender_rank.ORG_LEVELS == Level.ORG_STRING_TO_LEVEL
    assert invite_sender_rank.ADMIN == Level.ADMIN
    assert invite_sender_rank.WORKSPACE_ADMIN_ROLE == OrganizationRoles.WORKSPACE_ADMIN
    assert invite_sender_rank.PENDING == InviteStatus.PENDING


@pytest.mark.integration
@pytest.mark.api
def test_the_migrations_selection_is_pinned_to_a_fixed_matrix(
    organization, workspace, other_org
):
    """Migration 0041 imports its rule from ``invite_sender_rank``, so an edit
    there changes what the migration marks on a fresh database. The invites
    ``_marked`` returns for this matrix of sender rows and invite shapes are
    written out here, not computed, so such an edit shows up as a change to
    the migration."""
    module = _backfill_module()
    admin, owner, member, pair = (
        OrganizationRoles.ADMIN,
        OrganizationRoles.OWNER,
        OrganizationRoles.MEMBER,
        OrganizationRoles.WORKSPACE_ADMIN,
    )

    def here(name, role, level, **row):
        return _sender_here(f"pin-{name}@example.com", organization, role, level, **row)

    senders: dict[str, User] = {
        "owner_row": here("owner", owner, Level.OWNER),
        "admin_row": here("admin", admin, Level.ADMIN),
        "member_row": here("member", member, Level.MEMBER),
        "no_level_owner": here("null-owner", owner, None),
        "no_level_admin": here("null-admin", admin, None),
        "no_level_member": here("null-member", member, None),
        "workspace_admin_at_8": here("pair", pair, Level.ADMIN),
        "workspace_admin_no_level": here("pair-null", pair, None),
        "workspace_admin_label_no_level": here("label-null", "Workspace Admin", None),
        "workspace_admin_label_at_8": here("label-8", "Workspace Admin", Level.ADMIN),
        "workspace_admin_at_15": here("pair-15", pair, Level.OWNER),
        "inactive_admin_row": here("inactive", admin, Level.ADMIN, active=False),
        "deleted_admin_row": here("deleted", admin, Level.ADMIN, deleted=True),
        "admin_row_elsewhere": _sender_here(
            "pin-elsewhere@example.com", other_org, admin, Level.ADMIN
        ),
        "legacy_admin_no_row": _legacy_sender(
            "pin-legacy@example.com", organization, admin
        ),
    }
    invites: dict[str, OrganizationInvite] = {
        name: _invite_from(
            sender, organization, workspace, f"pin-to-{name.replace('_', '-')}@x.com"
        )
        for name, sender in senders.items()
    }
    invites["admin_row_not_pending"] = _invite_from(
        senders["admin_row"], organization, workspace, "pin-not-pending@x.com"
    )
    OrganizationInvite.objects.filter(id=invites["admin_row_not_pending"].id).update(
        status=InviteStatus.EXPIRED
    )
    invites["no_sender"] = _invite_from(None, organization, workspace, "pin-none@x.com")
    batch: list[tuple] = list(
        OrganizationInvite.objects.filter(
            id__in=[invite.id for invite in invites.values()]
        ).values_list(*module.BATCH_COLUMNS)
    )

    marked: set = module._marked(django_apps, connection.alias, batch)

    assert {name for name, invite in invites.items() if invite.id in marked} == {
        "owner_row",
        "admin_row",
        "no_level_owner",
        "no_level_admin",
        "workspace_admin_label_at_8",
        "workspace_admin_at_15",
    }


# =============================================================================
# An invite leaving Pending keeps every inactive row here (leave_pending)
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("then", ["sign_in", "cancel_and_reactivate"])
def test_an_attach_keeps_the_row_of_the_expired_invite_it_replaces(
    then,
    org_admin,
    org_admin_client,
    ws_admin,
    auth_client,
    organization,
    workspace,
    make_account,
):
    """An Admin invite in flight with no stored rank, from a sender demoted
    since, with the row the legacy dual write left waiting on it. It
    expires, and a Workspace Admin's invite to the same address closes it
    and creates a fresh one: the old invite leaves Pending and the row
    stays, inactive. The fresh invite, sent below org Admin, reads that row
    as a removal: signing in refuses it and leaves it pending. Or it is
    cancelled, the row still stays, the demoted sender's Reactivate is
    refused, and only the Owner's turns it on."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    OrganizationInvite.objects.filter(id=invite.id).update(
        sent_by_org_admin=None, created_at=timezone.now() - timedelta(days=8)
    )
    _change_rank(org_admin, organization, "demoted")

    replacement, changed = address_invite.upsert_pending_invite(
        organization=organization,
        email=account.email,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=ws_admin,
    )

    assert changed is True
    assert replacement.id != invite.id
    assert replacement.sent_by_org_admin is False
    invite.refresh_from_db()
    assert invite.status == InviteStatus.EXPIRED
    row = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)

    if then == "sign_in":
        _idp_sign_in(account)
        replacement.refresh_from_db()
        assert replacement.status == InviteStatus.PENDING
        assert replacement.accepted_by_id is None
        assert account.get_membership_level(organization) is None
        row.refresh_from_db()
        assert (row.is_active, row.deleted) == (False, False)
        with pytest.raises(InviteReadmitRefused):
            replacement.accept(account)
        return

    response = auth_client.delete(
        CANCEL_URL, {"invite_id": str(replacement.id)}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    refused = org_admin_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)

    response = auth_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("stored", [None, True])
def test_an_attach_keeps_the_row_of_a_member_removed_with_no_trace(
    stored, org_admin, ws_admin, organization, workspace, make_account
):
    """An account added here with no invite and then removed, so nothing
    shows it was ever a member here (``_was_member_here``), and an org
    Admin's invite to it that expired: none stored (0041 reads no invite
    past its 7 days), or True. A Workspace Admin's invite to the address
    closes it and creates a fresh one, sent below org Admin. The removed
    member's row stays as it was, so signing in refuses the fresh invite as
    a readmit and leaves it pending, and no membership is turned on."""
    account = make_account("active_elsewhere")
    row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    expired = _invite_from(org_admin, organization, workspace, account.email)
    OrganizationInvite.objects.filter(id=expired.id).update(
        sent_by_org_admin=stored, created_at=timezone.now() - timedelta(days=8)
    )

    fresh, changed = address_invite.upsert_pending_invite(
        organization=organization,
        email=account.email,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=ws_admin,
    )

    assert changed is True
    assert fresh.id != expired.id
    assert fresh.sent_by_org_admin is False
    expired.refresh_from_db()
    assert expired.status == InviteStatus.EXPIRED
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)

    _idp_sign_in(account)

    fresh.refresh_from_db()
    assert fresh.status == InviteStatus.PENDING
    assert fresh.accepted_by_id is None
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None
    with pytest.raises(InviteReadmitRefused):
        fresh.accept(account)
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=organization, is_active=True
    ).exists()


def _removed_with_no_trace(make_account, organization):
    """An account active elsewhere, added here with no invite and then
    removed: its inactive row here, and nothing that shows it was ever a
    member here (``_was_member_here``)."""
    account = make_account("active_elsewhere")
    row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    return account, row


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("stored", [None, True])
@pytest.mark.parametrize("canceller", ["workspace_admin", "org_admin"])
def test_every_cancel_keeps_a_removed_members_row(
    canceller,
    stored,
    org_admin,
    org_admin_client,
    ws_admin_client,
    organization,
    workspace,
    make_account,
):
    """A member removed with no trace, and an org Admin's live Viewer invite
    to the address: none stored, or True. A Workspace Admin may cancel it,
    as its workspace is theirs, and so may an org Admin: either way the
    invite leaves Pending and the row stays, so a later invite sent below
    org Admin to the address is refused at sign-in as a readmit."""
    account, row = _removed_with_no_trace(make_account, organization)
    invite = _invite_from(org_admin, organization, workspace, account.email)
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=stored)
    client = ws_admin_client if canceller == "workspace_admin" else org_admin_client

    response = client.delete(CANCEL_URL, {"invite_id": str(invite.id)}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)

    _invited_by_ws_admin(ws_admin_client, workspace, account)
    again = _pending(organization, account.email)
    assert again.sent_by_org_admin is False
    _idp_sign_in(account)

    again.refresh_from_db()
    assert again.status == InviteStatus.PENDING
    assert again.accepted_by_id is None
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None
    with pytest.raises(InviteReadmitRefused):
        again.accept(account)


@pytest.mark.integration
@pytest.mark.api
def test_a_cancel_by_an_org_admin_demoted_meanwhile_keeps_the_row(
    monkeypatch, org_admin, org_admin_client, organization, workspace, make_account
):
    """A cancel locks the canceller's account row and then the invite row,
    and never drops a row, whatever the canceller's rank. An org Admin
    demoted after the request's checks, just before those locks: the invite
    is cancelled and the removed member's row stays."""
    account, row = _removed_with_no_trace(make_account, organization)
    invite = _invite_from(org_admin, organization, workspace, account.email)
    real_lock_row = User.lock_row

    def demoted_first(locked):
        if locked.pk == org_admin.pk:
            _change_rank(org_admin, organization, "demoted")
        real_lock_row(locked)

    monkeypatch.setattr(User, "lock_row", demoted_first)

    response = org_admin_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    sender_row = OrganizationMembership._base_manager.get(
        user=org_admin, organization=organization
    )
    assert sender_row.level == Level.MEMBER


@pytest.mark.integration
@pytest.mark.api
def test_a_cancel_checks_the_grant_on_the_invite_as_locked(
    monkeypatch, org_admin, org_admin_client, organization, workspace, make_account
):
    """The grant is checked again on the invite row as locked. An org Admin's
    Viewer invite raised to Owner after the request's checks, just before the
    locks, is no longer one an org Admin may cancel: refused, nothing
    written."""
    account, row = _removed_with_no_trace(make_account, organization)
    invite = _invite_from(org_admin, organization, workspace, account.email)
    real_lock_row = User.lock_row

    def raised_first(locked):
        if locked.pk == org_admin.pk:
            OrganizationInvite.objects.filter(id=invite.id).update(level=Level.OWNER)
        real_lock_row(locked)

    monkeypatch.setattr(User, "lock_row", raised_first)

    response = org_admin_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("canceller", ["workspace_admin", "org_admin"])
def test_every_cancel_keeps_a_deactivated_accounts_rows(
    canceller,
    org_admin,
    org_admin_client,
    ws_admin_client,
    organization,
    workspace,
    make_account,
):
    """A deactivated account (turned off by another organization) and an org
    Admin's invite stored True. A Workspace Admin's cancel and an org
    Admin's both keep the row waiting on it."""
    account, row = _removed_with_no_trace(make_account, organization)
    User.objects.filter(pk=account.pk).update(
        is_active=False, deactivation_source=str(uuid.uuid4())
    )
    invite = _invite_from(org_admin, organization, workspace, account.email)
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=True)
    client = ws_admin_client if canceller == "workspace_admin" else org_admin_client

    response = client.delete(CANCEL_URL, {"invite_id": str(invite.id)}, format="json")

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)


@pytest.mark.integration
@pytest.mark.api
def test_an_expired_link_falls_back_on_its_rows_before_the_invite_leaves_pending(
    auth_client, organization, workspace
):
    """An account the Owner's invite created, never activated, opens its
    link after the invite expired. The link falls back on the rows the
    invite wrote and turns them on first; the invite then leaves Pending
    (``leave_pending``), which keeps every row, so the membership it fell
    back on stays."""
    address = "expired-link.invitee@example.com"
    response = _post(auth_client, "organization_invite", workspace, address)
    assert response.status_code == status.HTTP_200_OK, response.json()
    account = User.objects.get(email=address)
    invite = _pending(organization, address)
    assert invite.sent_by_org_admin is True
    OrganizationInvite.objects.filter(id=invite.id).update(
        created_at=timezone.now() - timedelta(days=8)
    )

    activated = WorkspaceAwareAPIClient().post(
        _accept_link(account), ACCEPT_BODY, format="json"
    )

    assert activated.status_code == status.HTTP_200_OK, activated.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.EXPIRED
    row = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (row.is_active, row.deleted) == (True, False)
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("leaves_by", ["attach", "cancel", "link"])
def test_an_invite_decided_false_keeps_its_row_off_on_every_exit(
    leaves_by,
    org_admin,
    org_admin_client,
    ws_admin,
    auth_client,
    organization,
    workspace,
    make_account,
):
    """An Admin invite in flight with no stored rank, from a sender demoted
    since, to an account active elsewhere that was never a member here: the
    legacy dual write left a row waiting on it. Signing in decides it False:
    the invite is cancelled with the stamp, in the same step, and the row
    stays inactive, so the invite has no exit from Pending left to take. A
    Workspace Admin's invite to the address then creates a fresh one, which
    is cancelled; or an admin's cancel finds no pending invite; or its link
    is opened and refused. On every path the row stays off: the demoted
    sender's Reactivate is refused, and only the Owner's turns it on."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=None)
    _change_rank(org_admin, organization, "demoted")

    _idp_sign_in(account)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    assert invite.status == InviteStatus.CANCELLED
    row = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)

    if leaves_by == "attach":
        replacement, changed = address_invite.upsert_pending_invite(
            organization=organization,
            email=account.email,
            workspace_access=[
                {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
            ],
            invited_by=ws_admin,
        )
        assert changed is True
        assert replacement.id != invite.id
        cancelled = auth_client.delete(
            CANCEL_URL, {"invite_id": str(replacement.id)}, format="json"
        )
        assert cancelled.status_code == status.HTTP_200_OK, cancelled.json()
    elif leaves_by == "cancel":
        cancelled = auth_client.delete(
            CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )
        assert cancelled.status_code == status.HTTP_400_BAD_REQUEST, cancelled.json()
        assert get_error_message("INVITE_NOT_FOUND") in json.dumps(cancelled.json())
    else:
        opened = WorkspaceAwareAPIClient().post(
            _accept_link(account, invite), ACCEPT_BODY, format="json"
        )
        assert opened.status_code != status.HTTP_200_OK, opened.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None

    refused = org_admin_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)

    response = auth_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_an_invite_decided_false_keeps_a_former_members_row(
    ws_admin, auth_client, organization, workspace, make_account
):
    """A Workspace Admin's invite with no stored rank to a member removed
    here. Signing in decides it False and refuses it; the removed member's
    row, which ``_was_member_here`` supports, is no row waiting on the
    invite and stays, through a later cancel too, for Reactivate."""
    former = make_account("former_member_here")
    invite = _invite_from(ws_admin, organization, workspace, former.email)

    _idp_sign_in(former)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False
    assert invite.status == InviteStatus.PENDING
    row = OrganizationMembership._base_manager.get(
        user=former, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)
    assert former.get_membership_level(organization) is None

    response = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)


@pytest.mark.integration
@pytest.mark.api
def test_a_cancel_after_an_admin_resend_keeps_a_removed_members_row(
    ws_admin_client, auth_client, organization, workspace, make_account
):
    """A Workspace Admin's invite to a member removed here, which the Owner
    resends: stored True as the Owner's, though it wrote no membership. Once
    cancelled, the removed member's row stays (``_was_member_here``
    supports it, whatever the stored rank), so a later invite below org
    Admin is still refused as a readmit."""
    former = make_account("former_member_here")
    _invited_by_ws_admin(ws_admin_client, workspace, former)
    invite = _pending(organization, former.email)
    assert invite.sent_by_org_admin is False

    resent = auth_client.post(RESEND_URL, {"invite_id": str(invite.id)}, format="json")
    assert resent.status_code == status.HTTP_200_OK, resent.json()
    invite.refresh_from_db()
    assert invite.sent_by_org_admin is True
    cancelled = auth_client.delete(
        CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
    )
    assert cancelled.status_code == status.HTTP_200_OK, cancelled.json()

    row = OrganizationMembership._base_manager.get(
        user=former, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)

    _invited_by_ws_admin(ws_admin_client, workspace, former)
    again = _pending(organization, former.email)
    _idp_sign_in(former)

    again.refresh_from_db()
    assert again.status == InviteStatus.PENDING
    assert former.get_membership_level(organization) is None
    with pytest.raises(InviteReadmitRefused):
        again.accept(former)


@pytest.mark.integration
@pytest.mark.api
def test_a_member_removed_with_no_trace_is_refused_and_the_invite_cancelled(
    org_admin, ws_admin_client, organization, workspace, make_account
):
    """An account added here with no invite and then removed, so nothing
    shows it was ever a member here (``_was_member_here``), and an invite
    with no stored rank that an older process wrote during the rollout,
    from a sender below org Admin now. The first sign-in refuses it: the
    removed member's row reads as one waiting on the invite, so the invite
    is cancelled with the stamp, and the row stays as it was, inactive. A
    Workspace Admin then invites the address: the row still reads as a
    removal, so the second sign-in refuses that invite as a readmit and
    leaves it pending, and no membership is turned on."""
    account = make_account("active_elsewhere")
    row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    _mark_pending_invites()
    invite = _invite_from(org_admin, organization, workspace, account.email)
    _change_rank(org_admin, organization, "demoted")
    assert invite.sent_by_org_admin is None

    _idp_sign_in(account)

    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    assert invite.sent_by_org_admin is False
    assert invite.accepted_by_id is None
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None

    _invited_by_ws_admin(ws_admin_client, workspace, account)
    again = _pending(organization, account.email)
    assert again.id != invite.id
    assert again.sent_by_org_admin is False

    _idp_sign_in(account)

    again.refresh_from_db()
    assert again.status == InviteStatus.PENDING
    assert again.sent_by_org_admin is False
    assert again.accepted_by_id is None
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None
    with pytest.raises(InviteReadmitRefused):
        again.accept(account)
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=organization, is_active=True
    ).exists()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("then", ["owner_reinvite", "owner_reactivate"])
def test_a_placeholder_row_is_refused_once_and_only_an_org_admin_turns_it_on(
    then,
    org_admin,
    org_admin_client,
    auth_client,
    organization,
    workspace,
    make_account,
):
    """An account active elsewhere and never a member here, invited by an
    org Admin before the sender's rank was stored: the legacy dual write
    left a row waiting on the invite. The sender is demoted since. The
    accept refuses it once, with the usual answer: the invite is cancelled
    and the row kept, inactive. A second sign-in has no invite to accept,
    a resend finds no pending invite to bring back, and the demoted
    sender's Reactivate is refused. The Owner's new invite, stored as an org
    Admin's, does not turn it on: it stays pending and the row inactive
    until the account accepts it, and the accept turns it on. The Owner's
    Reactivate is the one way to turn it on without an accept."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=None)
    _change_rank(org_admin, organization, "demoted")

    with pytest.raises(InviteReadmitRefused) as refused:
        OrganizationInvite.objects.get(id=invite.id).accept(account)

    assert str(refused.value) == READMIT_REFUSED_MESSAGE
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    assert invite.sent_by_org_admin is False
    row = OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )
    assert (row.is_active, row.deleted) == (False, False)

    _idp_sign_in(account)
    resent = auth_client.post(RESEND_URL, {"invite_id": str(invite.id)}, format="json")
    assert resent.status_code == status.HTTP_400_BAD_REQUEST, resent.json()
    assert get_error_message("INVITE_NOT_FOUND") in json.dumps(resent.json())
    denied = org_admin_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )
    assert denied.status_code == status.HTTP_403_FORBIDDEN, denied.json()
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None

    if then == "owner_reactivate":
        response = auth_client.post(
            REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert account.get_membership_level(organization) == Level.VIEWER
        invite.refresh_from_db()
        assert invite.status == InviteStatus.CANCELLED
        return

    response = _post(auth_client, "organization_invite", workspace, account.email)

    assert response.status_code == status.HTTP_200_OK, response.json()
    renewed = OrganizationInvite.objects.exclude(id=invite.id).get(
        organization=organization, target_email=account.email
    )
    assert renewed.sent_by_org_admin is True
    assert renewed.status == InviteStatus.PENDING
    assert renewed.accepted_by_id is None
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    assert account.get_membership_level(organization) is None

    renewed.accept(account)

    renewed.refresh_from_db()
    assert renewed.status == InviteStatus.ACCEPTED
    assert renewed.accepted_by_id == account.id
    assert account.get_membership_level(organization) == Level.VIEWER
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED


@pytest.mark.integration
@pytest.mark.api
def test_the_migration_leaves_a_value_stored_after_its_batch_was_read(
    monkeypatch, org_admin, organization, workspace
):
    """Between a batch's SELECT and its UPDATE an accept stores a value on
    one of its invites. The UPDATE writes only where none is stored
    (``sent_by_org_admin IS NULL``), so that value stays; the others in the
    batch are marked."""
    module = _backfill_module()
    rows = _org_admin_invites(organization, workspace, org_admin, 3)
    raced = rows[1]
    real_marked = module._marked

    def stored_meanwhile(apps, alias, batch):
        marked = real_marked(apps, alias, batch)
        assert raced.id in marked
        OrganizationInvite.objects.filter(id=raced.id).update(sent_by_org_admin=False)
        return marked

    monkeypatch.setattr(module, "_marked", stored_meanwhile)
    _mark_pending_invites()

    stored: dict = {
        row.id: OrganizationInvite.objects.get(id=row.id).sent_by_org_admin
        for row in rows
    }
    assert stored == {rows[0].id: True, raced.id: False, rows[2].id: True}


# =============================================================================
# Second factors are added from a session the invite link did not start
# =============================================================================


TOTP_SETUP_URL = "/accounts/2fa/totp/setup/"
TOTP_CONFIRM_URL = "/accounts/2fa/totp/confirm/"
PASSKEY_OPTIONS_URL = "/accounts/passkey/register/options/"
PASSKEY_VERIFY_URL = "/accounts/passkey/register/verify/"
RECOVERY_CODES_URL = "/accounts/2fa/recovery-codes/regenerate/"


def _session_client(access):
    client = WorkspaceAwareAPIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client


@pytest.mark.integration
@pytest.mark.api
def test_an_invite_link_session_cannot_add_a_second_factor(mailed_elsewhere):
    """Whoever opened the link set the password and holds the session it
    returned. That session gets the same refusal setting up or confirming
    TOTP, registering a passkey or making recovery codes, and nothing is
    stored, so no factor it added can outlast a reset by mail."""
    account, _elsewhere, link_session, _link, _token = mailed_elsewhere
    assert _stored_origin(link_session["access"]) == AUTH_ORIGIN_INVITE_LINK
    client = _session_client(link_session["access"])

    for url, body in (
        (TOTP_SETUP_URL, {}),
        (TOTP_CONFIRM_URL, {"code": "123456"}),
        (PASSKEY_OPTIONS_URL, {}),
        (PASSKEY_VERIFY_URL, {"credential": "{}"}),
        (RECOVERY_CODES_URL, {"code": "123456"}),
    ):
        response = client.post(url, body, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN, url
        assert "sign_in_again" in response.content.decode(), url

    assert not UserTOTPDevice.objects.filter(user=account).exists()
    assert not WebAuthnCredential.objects.filter(user=account).exists()
    assert not RecoveryCode.objects.filter(user=account).exists()
    assert cache.get(f"webauthn_reg_challenge:{account.id}") is None


@pytest.mark.integration
@pytest.mark.api
def test_a_signed_in_session_still_adds_a_second_factor(mailed_elsewhere):
    """After a normal sign-in, the same account gets passkey registration
    options, sets up and confirms TOTP and makes recovery codes, as before."""
    account, _elsewhere, _link_session, _link, _token = mailed_elsewhere
    session = _sign_in(account.email)
    assert _stored_origin(session["access"]) == AUTH_ORIGIN_PASSWORD
    client = _session_client(session["access"])

    options = client.post(PASSKEY_OPTIONS_URL, {}, format="json")
    assert options.status_code == status.HTTP_200_OK, options.json()
    assert "challenge" in options.json()

    setup = client.post(TOTP_SETUP_URL, {}, format="json")
    assert setup.status_code == status.HTTP_200_OK, setup.json()
    code = pyotp.TOTP(setup.json()["secret"]).now()
    confirmed = client.post(TOTP_CONFIRM_URL, {"code": code}, format="json")
    assert confirmed.status_code == status.HTTP_200_OK, confirmed.json()
    assert User.objects.get(pk=account.pk).has_2fa_enabled

    recovery = confirmed.json()["recovery_codes"][0]
    regenerated = client.post(RECOVERY_CODES_URL, {"code": recovery}, format="json")
    assert regenerated.status_code == status.HTTP_200_OK, regenerated.json()


# =============================================================================
# Second factors are removed from a session the invite link did not start
# =============================================================================


TOTP_DISABLE_URL = "/accounts/2fa/totp/"
PASSKEYS_URL = "/accounts/passkeys/"


def _with_both_factors(account):
    """A confirmed TOTP device and one passkey on ``account``; returns the
    TOTP secret and the passkey."""
    _device, _uri, secret = create_totp_device(account)
    assert confirm_totp_device(account, pyotp.TOTP(secret).now())
    passkey = WebAuthnCredential.objects.create(
        user=account,
        name="Laptop",
        credential_id="synthetic-credential-id",
        public_key="synthetic-public-key",
    )
    return secret, passkey


@pytest.mark.integration
@pytest.mark.api
def test_an_invite_link_session_cannot_remove_a_second_factor(mailed_elsewhere):
    """The link's session gets the same refusal disabling TOTP or deleting a
    passkey, with a valid code, and both factors stay."""
    account, _elsewhere, link_session, _link, _token = mailed_elsewhere
    assert _stored_origin(link_session["access"]) == AUTH_ORIGIN_INVITE_LINK
    secret, passkey = _with_both_factors(account)
    client = _session_client(link_session["access"])
    code = pyotp.TOTP(secret).now()

    for response in (
        client.delete(TOTP_DISABLE_URL, {"code": code}, format="json"),
        client.delete(f"{PASSKEYS_URL}{passkey.id}/"),
    ):
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "sign_in_again" in response.content.decode()

    assert UserTOTPDevice.objects.filter(user=account, confirmed=True).exists()
    assert WebAuthnCredential.objects.filter(id=passkey.id).exists()


@pytest.mark.integration
@pytest.mark.api
def test_a_signed_in_session_still_removes_a_second_factor(mailed_elsewhere):
    """After a normal sign-in, the same account deletes its passkey and
    disables TOTP, as before."""
    account, _elsewhere, _link_session, _link, _token = mailed_elsewhere
    session = _sign_in(account.email)
    assert _stored_origin(session["access"]) == AUTH_ORIGIN_PASSWORD
    secret, passkey = _with_both_factors(account)
    client = _session_client(session["access"])

    deleted = client.delete(f"{PASSKEYS_URL}{passkey.id}/")
    assert deleted.status_code == status.HTTP_204_NO_CONTENT, deleted.content
    code = pyotp.TOTP(secret).now()
    disabled = client.delete(TOTP_DISABLE_URL, {"code": code}, format="json")
    assert disabled.status_code == status.HTTP_200_OK, disabled.json()

    assert not UserTOTPDevice.objects.filter(user=account).exists()
    assert not WebAuthnCredential.objects.filter(user=account).exists()


# =============================================================================
# No path turns a membership on without the invitee's own accept, except an
# organization Admin's or Owner's Reactivate
# =============================================================================


MEMBER_REMOVE_URL = "/accounts/organization/members/remove/"


def _org_row(account, organization):
    return OrganizationMembership._base_manager.get(
        user=account, organization=organization
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("leaves_by", ["workspace_admin_cancel", "member_remove"])
def test_an_org_admin_reinvite_never_turns_on_a_kept_row(
    leaves_by,
    org_admin_client,
    ws_admin_client,
    organization,
    workspace,
    make_account,
):
    """An org Admin invites an account active elsewhere: the dual write
    leaves an inactive row here. The invite leaves Pending (a Workspace
    Admin's cancel, or an org Admin removing the person, who has not joined)
    and the row is kept. A later org Admin re-invite does not turn it on and
    does not mark the invite accepted: the row stays inactive and the new
    invite pending through a sign-in, until the account accepts with the
    mailed token; that accept turns it on."""
    account, invite = _invited_by_org_admin(
        org_admin_client, organization, workspace, make_account
    )
    if leaves_by == "workspace_admin_cancel":
        left = ws_admin_client.delete(
            CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )
    else:
        left = org_admin_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(account.id)}, format="json"
        )
    assert left.status_code == status.HTTP_200_OK, left.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row = _org_row(account, organization)
    assert (row.is_active, row.deleted) == (False, False)

    response = _post(org_admin_client, "organization_invite", workspace, account.email)

    assert response.status_code == status.HTTP_200_OK, response.json()
    renewed = _pending(organization, account.email)
    assert renewed.id != invite.id
    assert renewed.accepted_by_id is None
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)
    assert not WorkspaceMembership._base_manager.filter(
        user=account, workspace__organization=organization, is_active=True
    ).exists()

    # A sign-in alone shows no mailbox: the invite stays pending.
    session = _sign_in(account.email, "elsewherepassword123")
    renewed.refresh_from_db()
    assert renewed.status == InviteStatus.PENDING
    row.refresh_from_db()
    assert row.is_active is False

    accepted = _accept_with_token(
        session["access"], make_invite_accept_token(account, renewed)
    )

    assert accepted.status_code == status.HTTP_200_OK, accepted.json()
    renewed.refresh_from_db()
    assert renewed.status == InviteStatus.ACCEPTED
    assert renewed.accepted_by_id == account.id
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_an_owner_workspace_invite_never_turns_on_a_kept_row(
    auth_client, organization, workspace, make_account
):
    """The legacy workspace invite, by an Owner, of a member removed here:
    the inactive row is left as it is and no workspace row is turned on. The
    address gets a pending invite instead, and the member's accept with the
    mailed token turns the membership on."""
    former = make_account("former_member_here")
    before = _account_state(former)

    response = _post(auth_client, "workspace_invite", workspace, former.email)

    assert response.status_code == status.HTTP_200_OK, response.json()
    [result] = response.json()["result"]["results"]
    assert result["status"] == "invited"
    assert _account_state(former) == before
    invite = _pending(organization, former.email)
    assert invite.sent_by_org_admin is True
    assert invite.accepted_by_id is None

    session = _sign_in(former.email, "formerpassword123")
    accepted = _accept_with_token(
        session["access"], make_invite_accept_token(former, invite)
    )

    assert accepted.status_code == status.HTTP_200_OK, accepted.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert _org_row(former, organization).is_active is True


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("leaves_by", ["cancel", "member_remove"])
def test_the_rows_of_an_account_never_active_go_with_its_invite(
    leaves_by, auth_client, organization, workspace
):
    """The one exception to keeping rows: an account the Owner's invite
    created, never active, holds no removal. A cancel or a removal ends the
    invite and soft-deletes its rows, so the Admin row the invite wrote is
    not left for the account's own link to fall back on later."""
    address = "never-active.invitee@example.com"
    response = _post(
        auth_client, "organization_invite", workspace, address, org_level=Level.ADMIN
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    account = User.objects.get(email=address)
    assert account.is_active is False
    invite = _pending(organization, address)

    if leaves_by == "cancel":
        left = auth_client.delete(
            CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )
    else:
        left = auth_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(account.id)}, format="json"
        )

    assert left.status_code == status.HTTP_200_OK, left.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row = _org_row(account, organization)
    assert (row.is_active, row.deleted) == (False, True)
    assert not WorkspaceMembership._base_manager.filter(
        user=account, workspace__organization=organization, deleted=False
    ).exists()


@pytest.mark.integration
@pytest.mark.api
def test_an_expired_later_invite_never_turns_on_a_cancelled_admin_row(
    ws_admin_client, auth_client, organization, workspace
):
    """The Owner invites a new address at Admin, then cancels: the account,
    never active, loses its rows here. A Workspace Admin then invites the
    address, and that invite expires. The account's own link is opened: it
    has no row here to fall back on, so it is refused, and no Admin
    membership is active."""
    address = "cancelled-admin.invitee@example.com"
    response = _post(
        auth_client, "organization_invite", workspace, address, org_level=Level.ADMIN
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    account = User.objects.get(email=address)
    first = _pending(organization, address)
    cancelled = auth_client.delete(
        CANCEL_URL, {"invite_id": str(first.id)}, format="json"
    )
    assert cancelled.status_code == status.HTTP_200_OK, cancelled.json()
    assert _org_row(account, organization).deleted is True

    with patch.object(address_invite, "enqueue_invite_delivery"):
        later = _post(ws_admin_client, "workspace_invite", workspace, address)
    assert later.status_code == status.HTTP_200_OK, later.json()
    expiring = _pending(organization, address)
    OrganizationInvite.objects.filter(id=expiring.id).update(
        created_at=timezone.now() - timedelta(days=30)
    )

    opened = WorkspaceAwareAPIClient().post(
        _accept_link(account), ACCEPT_BODY, format="json"
    )

    assert opened.status_code == status.HTTP_400_BAD_REQUEST, opened.json()
    account.refresh_from_db()
    assert account.is_active is False
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=organization, is_active=True
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user=account, workspace__organization=organization, is_active=True
    ).exists()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("leaves_by", ["cancel", "member_remove"])
def test_a_never_active_accounts_row_for_another_org_survives(
    leaves_by, auth_client, organization, workspace, other_org, other_owner
):
    """An account the Owner's invite created, never active, also has a row
    waiting on another organization's pending invite. A cancel or removal
    here drops only its rows here; the other organization's row and invite
    stay as they are."""
    address = "two-orgs.invitee@example.com"
    response = _post(auth_client, "organization_invite", workspace, address)
    assert response.status_code == status.HTTP_200_OK, response.json()
    account = User.objects.get(email=address)
    elsewhere_row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=other_org,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        invited_by=other_owner,
        is_active=False,
    )
    elsewhere = OrganizationInvite.objects.create(
        organization=other_org,
        target_email=address,
        level=Level.VIEWER,
        invited_by=other_owner,
        sent_by_org_admin=True,
    )
    invite = _pending(organization, address)

    if leaves_by == "cancel":
        left = auth_client.delete(
            CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )
    else:
        left = auth_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(account.id)}, format="json"
        )

    assert left.status_code == status.HTTP_200_OK, left.json()
    assert _org_row(account, organization).deleted is True
    elsewhere_row.refresh_from_db()
    assert (elsewhere_row.is_active, elsewhere_row.deleted) == (False, False)
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.PENDING


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("leaves_by", ["cancel", "member_remove"])
def test_an_account_active_once_and_inactive_now_keeps_its_rows(
    leaves_by, user, auth_client, organization, workspace, make_account
):
    """An account active once and turned off since (by another organization)
    is not one never active: a cancel or removal here keeps its row,
    inactive and not deleted."""
    account, row = _removed_with_no_trace(make_account, organization)
    account.deactivate_account(str(uuid.uuid4()))
    account.refresh_from_db()
    assert account.is_active is False
    assert account.ever_activated is True
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=account.email,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=user,
        sent_by_org_admin=True,
    )

    if leaves_by == "cancel":
        left = auth_client.delete(
            CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )
    else:
        left = auth_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(account.id)}, format="json"
        )

    assert left.status_code == status.HTTP_200_OK, left.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["workspace_members", "workspace_invite"])
def test_an_attach_writes_no_row_for_an_account_another_org_created(
    endpoint,
    auth_client,
    organization,
    workspace,
    other_org,
    other_owner,
    other_workspace,
):
    """An account created for another organization's invite is attached
    here by the Owner: this organization's invite is written, and no
    membership row here. When the other organization's own link turns the
    account on, no row here goes live either."""
    address = "other-org-created.invitee@example.com"
    elsewhere = OrganizationInvite.objects.create(
        organization=other_org,
        target_email=address,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(other_workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=other_owner,
        sent_by_org_admin=True,
    )
    account, _password = address_invite._create_pending_account(
        address, other_org, other_owner, other_workspace
    )

    response = _post(auth_client, endpoint, workspace, address)

    assert response.status_code in (
        status.HTTP_200_OK,
        status.HTTP_201_CREATED,
    ), response.json()
    assert _pending(organization, address).accepted_by_id is None
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=organization
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user=account, workspace__organization=organization
    ).exists()

    activated = WorkspaceAwareAPIClient().post(
        _accept_link(account, elsewhere), ACCEPT_BODY, format="json"
    )

    assert activated.status_code == status.HTTP_200_OK, activated.json()
    account.refresh_from_db()
    assert account.is_active is True
    assert account.get_membership_level(other_org) == Level.VIEWER
    assert account.get_membership_level(organization) is None
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=organization, is_active=True
    ).exists()


@pytest.mark.integration
@pytest.mark.api
def test_removing_a_person_who_has_not_joined_keeps_a_removed_members_row(
    ws_admin_client, auth_client, organization, workspace, make_account
):
    """A member removed here, then invited by a Workspace Admin: stored
    False, refused at sign-in as a readmit, so the person shows as not
    joined. Removing them cancels the invite and keeps the row, inactive and
    not deleted, so a later invite below org Admin is still refused."""
    former = make_account("former_member_here")
    _invited_by_ws_admin(ws_admin_client, workspace, former)
    invite = _pending(organization, former.email)
    assert invite.sent_by_org_admin is False
    _idp_sign_in(former)
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    response = auth_client.delete(
        MEMBER_REMOVE_URL, {"user_id": str(former.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    row = _org_row(former, organization)
    assert (row.is_active, row.deleted) == (False, False)
    assert not WorkspaceMembership._base_manager.filter(
        user=former, workspace__organization=organization, deleted=True
    ).exists()

    _invited_by_ws_admin(ws_admin_client, workspace, former)
    again = _pending(organization, former.email)
    _idp_sign_in(former)
    again.refresh_from_db()
    assert again.status == InviteStatus.PENDING
    with pytest.raises(InviteReadmitRefused):
        again.accept(former)
    assert former.get_membership_level(organization) is None


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("routed_to_org_path", [False, True])
def test_reactivate_needs_an_org_admin_of_the_organization(
    routed_to_org_path,
    monkeypatch,
    org_admin_client,
    ws_admin_client,
    organization,
    workspace,
    make_account,
):
    """Turning an organization membership back on takes an org Admin or
    Owner here. A Workspace Admin below org Admin gets 403 and the row stays
    off, whether the request is routed to the workspace path or, with the
    request's organization context read otherwise, to the organization path
    (``is_org_admin_here``). An org Admin turns it on."""
    account = make_account("active_elsewhere")
    row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=False,
    )
    if routed_to_org_path:
        monkeypatch.setattr(
            "accounts.views.rbac_views._revocable_workspace_ids",
            lambda organization, actor: None,
        )

    refused = ws_admin_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )

    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.json()
    if routed_to_org_path:
        assert get_error_message("REACTIVATE_ORG_ADMIN_REQUIRED") in json.dumps(
            refused.json()
        )
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (False, False)

    response = org_admin_client.post(
        REACTIVATE_URL, {"user_id": str(account.id)}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    row.refresh_from_db()
    assert (row.is_active, row.deleted) == (True, False)


@pytest.mark.integration
@pytest.mark.api
def test_stamp_resent_by_writes_a_pending_invite_only_under_the_locks(
    user, ws_admin, organization, workspace, make_account
):
    """An Owner's resend stamp takes the Owner's account row lock and then
    the invite row lock, the order the other invite writes take, and reads
    the invite again under them: an invite a first decision has stamped
    False and cancelled meanwhile keeps its False; a pending one is stamped
    True."""
    account = make_account("active_elsewhere")
    cancelled = _invite_from(ws_admin, organization, workspace, account.email)
    stale = OrganizationInvite.objects.get(id=cancelled.id)
    OrganizationInvite.objects.filter(id=cancelled.id).update(
        status=InviteStatus.CANCELLED, sent_by_org_admin=False
    )

    stale.stamp_resent_by(user)

    cancelled.refresh_from_db()
    assert cancelled.sent_by_org_admin is False
    assert cancelled.status == InviteStatus.CANCELLED

    pending = _invite_from(ws_admin, organization, workspace, account.email)
    OrganizationInvite.objects.filter(id=pending.id).update(sent_by_org_admin=False)
    pending.refresh_from_db()

    with CaptureQueriesContext(connection) as queries:
        pending.stamp_resent_by(user)

    statements: list[str] = [query["sql"] for query in queries.captured_queries]
    account_table = f'"{User._meta.db_table}"'
    invite_table = f'"{OrganizationInvite._meta.db_table}"'
    account_locks: list[int] = [
        index
        for index, sql in enumerate(statements)
        if account_table in sql and "FOR NO KEY UPDATE" in sql
    ]
    invite_locks: list[int] = [
        index
        for index, sql in enumerate(statements)
        if invite_table in sql and "FOR UPDATE" in sql
    ]
    assert account_locks, statements
    assert invite_locks, statements
    assert account_locks[0] < invite_locks[0], statements
    pending.refresh_from_db()
    assert pending.sent_by_org_admin is True


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("case", ["active_elsewhere", "former_member_here"])
def test_an_active_account_is_sent_the_bound_link(
    case, ws_admin, organization, workspace, make_account, sent_emails
):
    """A password sign-in accepts nothing, so an active account's invite
    mail carries the link bound to the invite, not a note to sign in. Its
    token, under a normal sign-in, is the accept; the sign-in alone leaves
    the invite pending."""
    account = make_account(case)
    password = (
        "elsewherepassword123" if case == "active_elsewhere" else "formerpassword123"
    )
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email=account.email,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=ws_admin,
        sent_by_org_admin=True,
    )

    address_invite.deliver_address_invite(
        str(organization.id), account.email, str(ws_admin.id), str(workspace.id)
    )

    [mail] = sent_emails
    assert mail[1] == "invite_user.html"
    token = mail[2]["invite_link"].rstrip("/").split("/")[-1]
    assert invite_accept_token_matches(account, invite, token)

    session = _sign_in(account.email, password)
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    response = _accept_with_token(session["access"], token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_a_stamp_below_org_admin_writes_nothing(
    ws_admin, organization, workspace, make_account
):
    """An actor below org Admin, read under the locks, stores nothing."""
    account = make_account("active_elsewhere")
    invite = _invite_from(ws_admin, organization, workspace, account.email)
    OrganizationInvite.objects.filter(id=invite.id).update(sent_by_org_admin=False)
    invite.refresh_from_db()

    invite.stamp_resent_by(ws_admin)

    invite.refresh_from_db()
    assert invite.sent_by_org_admin is False


# =============================================================================
# The members endpoint: an account of this organization with no live row
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("rows", ["soft_deleted", "kept_off"])
def test_an_admin_add_of_an_account_with_no_live_row_waits_for_the_accept(
    rows,
    auth_client,
    organization,
    workspace,
    sent_emails,
    django_capture_on_commit_callbacks,
):
    """An account whose legacy organization is this one, with its row here
    soft-deleted (an older cancel or removal) or off (a removed member's):
    the Owner's add through the members endpoint writes no active row, new
    or turned back on. The address gets a pending invite and, once the
    request is committed, the link bound to it; the accept turns the
    membership on."""
    account = User.objects.create_user(
        email="no-live-row.member@example.com",
        password="nolivepassword123",
        name="No Live Row",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    if rows == "soft_deleted":
        OrganizationMembership._base_manager.filter(id=row.id).update(
            deleted=True, deleted_at=timezone.now()
        )

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        response = _post(auth_client, "workspace_members", workspace, account.email)

    assert response.status_code in (
        status.HTTP_200_OK,
        status.HTTP_201_CREATED,
    ), response.json()
    [added] = response.json()["result"]["added_users"]
    assert added["action"] == "invited"
    assert not OrganizationMembership._base_manager.filter(
        user=account, organization=organization, is_active=True
    ).exists()
    assert not WorkspaceMembership._base_manager.filter(
        user=account, workspace__organization=organization, is_active=True
    ).exists()
    invite = _pending(organization, account.email)
    assert invite.sent_by_org_admin is True
    # The mail goes out after commit, with the link bound to the invite.
    assert sent_emails == []
    for callback in callbacks:
        callback()
    [mail] = sent_emails
    assert mail[1] == "invite_user.html"
    token = mail[2]["invite_link"].rstrip("/").split("/")[-1]
    assert invite_accept_token_matches(account, invite, token)

    session = _sign_in(account.email, "nolivepassword123")
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING

    accepted = _accept_with_token(session["access"], token)

    assert accepted.status_code == status.HTTP_200_OK, accepted.json()
    assert account.get_membership_level(organization) == Level.VIEWER


# =============================================================================
# The token accept authorizes in its view: no organization context
# =============================================================================


def _token_mailed_for(organization, workspace, sender, account, sent_emails):
    """A pending invite here for ``account``'s address, and the token of the
    link the delivery task mails it."""
    OrganizationInvite.objects.create(
        organization=organization,
        target_email=account.email,
        level=Level.VIEWER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=sender,
        sent_by_org_admin=True,
    )
    sent_emails.clear()
    address_invite.deliver_address_invite(
        str(organization.id), account.email, str(sender.id), str(workspace.id)
    )
    [mail] = sent_emails
    assert mail[1] == "invite_user.html"
    return mail[2]["invite_link"].rstrip("/").split("/")[-1]


@pytest.mark.integration
@pytest.mark.api
def test_an_account_with_no_organization_accepts_with_the_token(
    user, organization, workspace, sent_emails
):
    """An active account with no membership anywhere and no legacy
    organization: authentication resolves none, and the accept still runs."""
    account = User.objects.create_user(
        email="no-org.person@example.com",
        password="noorgpassword123",
        name="No Org",
    )
    # Created with an organization in scope, which the post_save hook gives
    # it as its legacy one; this account has none.
    User.objects.filter(pk=account.pk).update(organization=None)
    account.refresh_from_db()
    token = _token_mailed_for(organization, workspace, user, account, sent_emails)
    session = _sign_in(account.email, "noorgpassword123")

    response = _accept_with_token(session["access"], token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_a_viewer_where_its_session_is_accepts_with_the_token(
    user, organization, workspace, other_org, other_workspace, sent_emails
):
    """An account that is only a Viewer in the workspace its session is in
    accepts another organization's invite: the accept writes nothing in that
    workspace, so authentication does not ask for a role there."""
    account = User.objects.create_user(
        email="viewer-elsewhere@example.com",
        password="viewerpassword123",
        name="Viewer Elsewhere",
        organization=other_org,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    org_row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=other_org,
        role=OrganizationRoles.MEMBER_VIEW_ONLY,
        level=Level.VIEWER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=other_workspace,
        user=account,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        organization_membership=org_row,
        is_active=True,
    )
    token = _token_mailed_for(organization, workspace, user, account, sent_emails)
    session = _sign_in(account.email, "viewerpassword123")
    client = WorkspaceAwareAPIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {session['access']}")

    response = client.post(
        ACCEPT_WITH_TOKEN_URL,
        {"token": token},
        format="json",
        HTTP_X_ORGANIZATION_ID=str(other_org.id),
        HTTP_X_WORKSPACE_ID=str(other_workspace.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(organization) == Level.VIEWER


def _legacy_account_with_a_deleted_row(organization):
    """An active account whose legacy organization is ``organization``, where
    its only row is soft-deleted: authentication resolves that organization
    and finds no membership in it."""
    account = User.objects.create_user(
        email="deleted-row.member@example.com",
        password="deletedrowpassword123",
        name="Deleted Row",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    row = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    OrganizationMembership._base_manager.filter(id=row.id).update(
        deleted=True, deleted_at=timezone.now()
    )
    return account


def _bearer_request(method, path, resolve_as=None):
    """A request with a bearer token, resolved as ``resolve_as`` (default:
    its own path), as authentication sees it."""
    from django.urls import resolve
    from rest_framework.request import Request
    from rest_framework.test import APIRequestFactory

    raw = APIRequestFactory().generic(
        method, path, HTTP_AUTHORIZATION="Bearer offline-fixture"
    )
    raw.resolver_match = resolve(resolve_as or path)
    return Request(raw)


class _NotASessionAuthentication(APIKeyAuthentication):
    """Another authenticator's JWT branch: not a person's session
    (``is_browser_session`` allows this class's own only)."""


@pytest.fixture
def offline_bearer(monkeypatch, organization):
    """Authentication's JWT branch for the soft-deleted legacy account,
    with the token decode stubbed."""
    from tfc.middleware.workspace_context import clear_workspace_context

    clear_workspace_context()
    account = _legacy_account_with_a_deleted_row(organization)
    monkeypatch.setattr(
        "accounts.authentication.decode_token",
        lambda _token: (account, "fixture-token", None),
    )
    yield account
    clear_workspace_context()


@pytest.mark.django_db
def test_the_token_accept_resolves_no_organization(offline_bearer):
    """A POST to the accept, in a person's session: no organization or
    workspace, in the request or in scope, for an account whose legacy
    organization has no membership of it."""
    from tfc.middleware.workspace_context import (
        get_current_organization,
        get_current_workspace,
    )

    request = _bearer_request("POST", ACCEPT_WITH_TOKEN_URL)

    assert APIKeyAuthentication().authenticate(request) == (
        offline_bearer,
        "fixture-token",
    )
    assert request.organization is None
    assert request.workspace is None
    assert get_current_organization() is None
    assert get_current_workspace() is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "case",
    ["get", "suffix", "sibling", "unmarked_view", "org_api_key", "not_a_session"],
)
def test_nothing_else_skips_the_organization_checks(case, offline_bearer, organization):
    """Only a POST to exactly the accept's path, resolved to its marked view,
    in a person's session with no organization API key, skips them. Every
    other request is refused as before: this account is no member of the
    organization authentication resolves for it."""
    from rest_framework.exceptions import PermissionDenied

    authentication = APIKeyAuthentication()
    if case == "get":
        request = _bearer_request("GET", ACCEPT_WITH_TOKEN_URL)
    elif case == "suffix":
        # The accept's own view, at a longer path.
        request = _bearer_request(
            "POST",
            f"{ACCEPT_WITH_TOKEN_URL}extra/",
            resolve_as=ACCEPT_WITH_TOKEN_URL,
        )
    elif case == "sibling":
        request = _bearer_request("POST", CANCEL_URL)
    elif case == "unmarked_view":
        # The accept's path, handled by another view.
        request = _bearer_request("POST", ACCEPT_WITH_TOKEN_URL, resolve_as=CANCEL_URL)
    else:
        request = _bearer_request("POST", ACCEPT_WITH_TOKEN_URL)
    if case == "org_api_key":
        request.org_api_key = SimpleNamespace(
            organization=organization, organization_id=organization.id
        )
    if case == "not_a_session":
        authentication = _NotASessionAuthentication()

    with pytest.raises(PermissionDenied, match="not a member of this organization"):
        authentication.authenticate(request)


# =============================================================================
# Attach paths: the bound invite mail goes out after commit
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("endpoint", ["workspace_members", "workspace_invite"])
def test_an_attach_sends_the_bound_link_once_committed(
    endpoint,
    ws_admin,
    ws_admin_client,
    auth_client,
    organization,
    workspace,
    sent_emails,
    django_capture_on_commit_callbacks,
):
    """The Owner adds an address whose account a Workspace Admin's invite
    created: the pending invite is refreshed to the grant, and its link is
    mailed only once the request is committed, bound to that invite."""
    account = _invited_by_workspace_admin(
        ws_admin_client, ws_admin, organization, workspace
    )
    sent_emails.clear()

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        response = _post(auth_client, endpoint, workspace, account.email)

    assert response.status_code in (
        status.HTTP_200_OK,
        status.HTTP_201_CREATED,
    ), response.json()
    assert sent_emails == []
    for callback in callbacks:
        callback()
    [mail] = sent_emails
    assert mail[1] == "invite_user.html"
    invite = _pending(organization, account.email)
    token = mail[2]["invite_link"].rstrip("/").split("/")[-1]
    assert invite_accept_token_matches(account, invite, token)

    activated = WorkspaceAwareAPIClient().post(
        _accept_link(account, invite), ACCEPT_BODY, format="json"
    )
    assert activated.status_code == status.HTTP_200_OK, activated.json()
    assert account.get_membership_level(organization) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_a_kept_row_invite_mail_waits_for_the_commit(
    auth_client,
    organization,
    workspace,
    make_account,
    sent_emails,
    django_capture_on_commit_callbacks,
):
    """The legacy workspace invite, by an Owner, of a member removed here:
    the invite mail is sent once the request is committed, not on it."""
    former = make_account("former_member_here")
    sent_emails.clear()

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        response = _post(auth_client, "workspace_invite", workspace, former.email)

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert sent_emails == []
    for callback in callbacks:
        callback()
    [mail] = sent_emails
    assert mail[1] == "invite_user.html"
    token = mail[2]["invite_link"].rstrip("/").split("/")[-1]
    assert invite_accept_token_matches(
        former, _pending(organization, former.email), token
    )


# =============================================================================
# The expired-link fallback turns on only the rows its own invite wrote
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_an_expired_link_never_turns_on_a_superseded_invites_row(
    ws_admin_client, auth_client, organization, workspace
):
    """The Owner invites a new address at Admin: the account, never active,
    gets an inactive Admin row. That invite expires. A Workspace Admin then
    invites the address at Viewer, which closes the expired one and writes
    no row; that invite expires too. The account's own link is opened: the
    invite it answers for wrote no row to fall back on, so it is refused,
    the Admin row stays off and the account inactive."""
    address = "superseded-admin.invitee@example.com"
    response = _post(
        auth_client, "organization_invite", workspace, address, org_level=Level.ADMIN
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    account = User.objects.get(email=address)
    first = _pending(organization, address)
    OrganizationInvite.objects.filter(id=first.id).update(
        created_at=timezone.now() - timedelta(days=8)
    )
    with patch.object(address_invite, "enqueue_invite_delivery"):
        later = _post(ws_admin_client, "workspace_invite", workspace, address)
    assert later.status_code == status.HTTP_200_OK, later.json()
    first.refresh_from_db()
    assert first.status == InviteStatus.EXPIRED
    second = _pending(organization, address)
    assert (second.level, second.sent_by_org_admin) == (Level.VIEWER, False)
    OrganizationInvite.objects.filter(id=second.id).update(
        created_at=timezone.now() - timedelta(days=8)
    )
    admin_row = _org_row(account, organization)
    assert (admin_row.is_active, admin_row.level) == (False, Level.ADMIN)

    opened = WorkspaceAwareAPIClient().post(
        _accept_link(account), ACCEPT_BODY, format="json"
    )

    assert opened.status_code == status.HTTP_400_BAD_REQUEST, opened.json()
    account.refresh_from_db()
    assert account.is_active is False
    admin_row.refresh_from_db()
    assert admin_row.is_active is False
    assert not WorkspaceMembership._base_manager.filter(
        user=account, workspace__organization=organization, is_active=True
    ).exists()


@pytest.mark.integration
@pytest.mark.api
def test_an_expired_link_turns_on_its_own_level_and_workspaces_only(
    auth_client, user, organization, workspace
):
    """The Owner invites a new address at Admin to two workspaces; it
    expires. The Owner's re-invite, at Viewer to one workspace, rewrites the
    organization row and that workspace's row, and leaves the second
    workspace's row as the first invite wrote it; it expires too. The
    account's own link turns on the Viewer row and the one workspace's row
    the re-invite offers, never the second workspace's."""
    second_workspace = Workspace.objects.create(
        name="Second Fallback Workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    address = "own-rows.invitee@example.com"
    response = auth_client.post(
        "/accounts/organization/invite/",
        {
            "emails": [address],
            "org_level": Level.ADMIN,
            "workspace_access": [
                {"workspace_id": str(ws.id), "level": Level.WORKSPACE_ADMIN}
                for ws in (workspace, second_workspace)
            ],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    account = User.objects.get(email=address)
    stale = timezone.now() - timedelta(days=8)
    OrganizationInvite.objects.filter(
        organization=organization, target_email=address
    ).update(created_at=stale)
    again = _post(auth_client, "organization_invite", workspace, address)
    assert again.status_code == status.HTTP_200_OK, again.json()
    OrganizationInvite.objects.filter(
        organization=organization, target_email=address
    ).update(created_at=stale)

    opened = WorkspaceAwareAPIClient().post(
        _accept_link(account), ACCEPT_BODY, format="json"
    )

    assert opened.status_code == status.HTTP_200_OK, opened.json()
    row = _org_row(account, organization)
    assert (row.is_active, row.level) == (True, Level.VIEWER)
    seats = {
        seat.workspace_id: seat
        for seat in WorkspaceMembership._base_manager.filter(user=account)
    }
    assert (seats[workspace.id].is_active, seats[workspace.id].level) == (
        True,
        Level.WORKSPACE_MEMBER,
    )
    assert seats[second_workspace.id].is_active is False
    assert account.get_membership_level(organization) == Level.VIEWER


# =============================================================================
# Cancel: the lock order
# =============================================================================


@pytest.mark.integration
@pytest.mark.api
def test_a_cancel_locks_the_accounts_then_the_invite_then_writes_rows(
    auth_client, organization, workspace
):
    """A cancel takes the account rows first, the canceller's and the
    invitee's, then the invite row, and only then writes membership rows:
    the order every invite write takes."""
    address = "lock-order.invitee@example.com"
    response = _post(auth_client, "organization_invite", workspace, address)
    assert response.status_code == status.HTTP_200_OK, response.json()
    invite = _pending(organization, address)

    with CaptureQueriesContext(connection) as queries:
        cancelled = auth_client.delete(
            CANCEL_URL, {"invite_id": str(invite.id)}, format="json"
        )

    assert cancelled.status_code == status.HTTP_200_OK, cancelled.json()
    statements: list[str] = [query["sql"] for query in queries.captured_queries]
    account_table = f'"{User._meta.db_table}"'
    invite_table = f'"{OrganizationInvite._meta.db_table}"'
    membership_table = f'"{OrganizationMembership._meta.db_table}"'
    account_locks = [
        index
        for index, sql in enumerate(statements)
        if account_table in sql and "FOR NO KEY UPDATE" in sql
    ]
    invite_locks = [
        index
        for index, sql in enumerate(statements)
        if invite_table in sql and "FOR UPDATE" in sql
    ]
    row_writes = [
        index
        for index, sql in enumerate(statements)
        if sql.startswith("UPDATE") and membership_table in sql
    ]
    assert invite_locks, statements
    assert row_writes, statements
    # Both accounts are locked before the invite row.
    assert len([i for i in account_locks if i < invite_locks[0]]) >= 2, statements
    assert invite_locks[0] < row_writes[0], statements


# =============================================================================
# The token accept: every full sign-in, and the stored token at sign-in
# =============================================================================


@pytest.mark.parametrize(
    ("origin", "second_factor", "accepts"),
    [
        ("password", False, True),
        ("password", True, False),
        ("password_2fa", True, True),
        ("passkey", False, True),
        ("passkey", True, True),
        ("passkey_unproven", False, False),
        ("passkey_unproven", True, False),
        ("saml", False, True),
        ("saml", True, False),
        ("google", False, True),
        ("google", True, False),
        ("github", False, True),
        ("github", True, False),
        ("microsoft", False, True),
        ("microsoft", True, False),
        ("invite_link", False, False),
        (None, False, False),
        ("unknown", False, False),
    ],
)
def test_which_sessions_may_accept_with_the_mailed_token(
    origin, second_factor, accepts, monkeypatch
):
    """Any full sign-in of the account: the second factor completed when one
    is enrolled, a passkey being one. Never a session an invite link
    started, nor one with no stored origin, nor a sign-in with a passkey
    added from a session that skipped the enrolled second factor."""
    from accounts.views.rbac_views import session_may_accept_invite

    account = SimpleNamespace(has_2fa_enabled=second_factor)

    assert session_may_accept_invite(origin, account) is accepts


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("origin", ["passkey", "google", "github", "microsoft"])
def test_a_sign_in_other_than_a_password_accepts_with_the_mailed_token(
    origin, mailed_elsewhere, other_org
):
    """A passkey or an identity provider's sign-in of the account, with the
    token mailed to its address, accepts the other organization's invite."""
    account, elsewhere, _link_session, _link, token = mailed_elsewhere
    access = issue_tokens(account, auth_origin=origin)["access"]
    assert _stored_origin(access) == origin
    # Issuing the session accepted nothing by itself.
    _assert_not_accepted(account, elsewhere, other_org)

    response = _accept_with_token(access, token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.ACCEPTED
    assert elsewhere.accepted_by_id == account.id
    assert account.get_membership_level(other_org) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("origin", ["google", "github", "microsoft"])
def test_an_identity_provider_session_skipping_the_second_factor_cannot_accept(
    origin, mailed_elsewhere, other_org
):
    """With a second factor enrolled, an identity provider's sign-in, which
    asks for none, is refused; a passkey sign-in of the same account
    accepts."""
    account, elsewhere, _link_session, _link, token = mailed_elsewhere
    access = issue_tokens(account, auth_origin=origin)["access"]
    _device, _uri, secret = create_totp_device(account)
    confirm_totp_device(account, pyotp.TOTP(secret).now())

    _assert_refused_accept(_accept_with_token(access, token))
    _assert_not_accepted(account, elsewhere, other_org)

    passkey = issue_tokens(account, auth_origin="passkey")["access"]
    response = _accept_with_token(passkey, token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(other_org) == Level.VIEWER


# A base64url string the registration and sign-in challenges decode from;
# the browser's answers to them are stubbed below.
SYNTHETIC_CHALLENGE = "c3ludGhldGljLWNoYWxsZW5nZQ"


def _add_a_passkey(access, account, credential_id):
    """Add a passkey with ``credential_id`` (bytes) to ``account`` through
    the registration endpoint, under the session ``access``. Returns the
    stored credential id, as a sign-in names it."""
    cache.set(f"webauthn_reg_challenge:{account.id}", SYNTHETIC_CHALLENGE, 120)
    registered = SimpleNamespace(
        credential_id=credential_id,
        credential_public_key=b"synthetic-public-key",
        sign_count=0,
        aaguid="",
        credential_backed_up=False,
    )
    client = WorkspaceAwareAPIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    with patch(
        "accounts.services.webauthn_service.verify_registration_response",
        return_value=registered,
    ):
        response = client.post(
            "/accounts/passkey/register/verify/",
            {"credential": {"id": "synthetic", "type": "public-key"}},
            format="json",
        )
    assert response.status_code == status.HTTP_201_CREATED, response.json()
    return WebAuthnCredential.objects.get(id=response.json()["id"]).credential_id


def _passkey_sign_in(stored_credential_id):
    """A passkey sign-in with the stored credential; the authenticator's
    answer is stubbed. Returns the session's access token."""
    session_id = f"synthetic-{uuid.uuid4().hex[:8]}"
    cache.set(
        f"webauthn_auth_challenge:{session_id}",
        json.dumps({"challenge": SYNTHETIC_CHALLENGE, "user_id": None}),
        120,
    )
    with patch(
        "accounts.services.webauthn_service.verify_authentication_response",
        return_value=SimpleNamespace(new_sign_count=1),
    ):
        response = WorkspaceAwareAPIClient().post(
            "/accounts/passkey/authenticate/verify/",
            {
                "session_id": session_id,
                "credential": {
                    "id": stored_credential_id,
                    "rawId": stored_credential_id,
                    "type": "public-key",
                    "response": {
                        "authenticatorData": "c3ludGhldGlj",
                        "clientDataJSON": "c3ludGhldGlj",
                        "signature": "c3ludGhldGlj",
                    },
                },
            },
            format="json",
        )
    assert response.status_code == status.HTTP_200_OK, response.json()
    return response.json()["access"]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("origin", ["google", "microsoft", "password", None])
def test_a_passkey_added_without_the_enrolled_second_factor_cannot_accept(
    origin, mailed_elsewhere, other_org
):
    """With a second factor enrolled, a session that did not complete it
    (an identity provider's, a password alone, or one with no stored origin)
    adds a passkey: a sign-in with that passkey is not a full sign-in, and
    the mailed token is refused under it. A passkey added from a session
    that completed the second factor counts, and its sign-in accepts.
    (Before, any passkey sign-in accepted.)"""
    account, elsewhere, _link_session, _link, token = mailed_elsewhere
    _device, _uri, secret = create_totp_device(account)
    confirm_totp_device(account, pyotp.TOTP(secret).now())

    partial = issue_tokens(account, auth_origin=origin)["access"]
    added = _add_a_passkey(partial, account, b"synthetic-key-added-partial")
    passkey_session = _passkey_sign_in(added)

    assert _stored_origin(passkey_session) == AUTH_ORIGIN_PASSKEY_UNPROVEN
    _assert_refused_accept(_accept_with_token(passkey_session, token))
    _assert_not_accepted(account, elsewhere, other_org)

    full = issue_tokens(account, auth_origin=AUTH_ORIGIN_PASSWORD_2FA)["access"]
    counted = _add_a_passkey(full, account, b"synthetic-key-added-in-full")
    counted_session = _passkey_sign_in(counted)

    assert _stored_origin(counted_session) == AUTH_ORIGIN_PASSKEY
    response = _accept_with_token(counted_session, token)
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(other_org) == Level.VIEWER


@pytest.mark.integration
@pytest.mark.api
def test_a_passkey_added_with_no_second_factor_enrolled_counts(
    mailed_elsewhere, other_org
):
    """With no second factor enrolled, a one-step session skips nothing: the
    passkey it adds counts, and its sign-in accepts with the mailed
    token."""
    account, _elsewhere, _link_session, _link, token = mailed_elsewhere
    google = issue_tokens(account, auth_origin="google")["access"]
    added = _add_a_passkey(google, account, b"synthetic-key-first-factor")
    passkey_session = _passkey_sign_in(added)

    assert _stored_origin(passkey_session) == AUTH_ORIGIN_PASSKEY
    response = _accept_with_token(passkey_session, token)
    assert response.status_code == status.HTTP_200_OK, response.json()
    assert account.get_membership_level(other_org) == Level.VIEWER


def _login(email, password=NEW_PASSWORD, **extra):
    return WorkspaceAwareAPIClient().post(
        "/accounts/token/",
        {"email": email, "password": password, **extra},
        format="json",
    )


@pytest.mark.integration
@pytest.mark.api
def test_a_password_sign_in_with_the_kept_token_lands_in_the_org_it_joins(
    mailed_elsewhere, organization, other_org
):
    """An account with no active organization signs in by password with the
    token of the link mailed to it: the token is accepted before the
    session's organization is decided, so the answer opens the session in
    the organization joined, and names it, instead of asking for org setup.
    (Before, the client sent the token only after the sign-in, which had
    already sent the person to org setup.)"""
    account, elsewhere, _link_session, _link, token = mailed_elsewhere
    OrganizationMembership._base_manager.filter(
        user=account, organization=organization
    ).update(is_active=False)

    without = _login(account.email)
    assert without.status_code == status.HTTP_200_OK, without.json()
    assert without.json().get("requires_org_setup") is True
    _assert_not_accepted(account, elsewhere, other_org)

    response = _login(account.email, invite_token=token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    body = response.json()
    assert body.get("requires_org_setup") is not True
    assert body["org_name"] == (other_org.display_name or other_org.name)
    assert "access" in body
    elsewhere.refresh_from_db()
    assert elsewhere.status == InviteStatus.ACCEPTED
    assert elsewhere.accepted_by_id == account.id
    assert account.get_membership_level(other_org) == Level.VIEWER
    assert _stored_origin(body["access"]) == "password"


@pytest.mark.integration
@pytest.mark.api
def test_a_refused_kept_token_never_fails_the_sign_in(
    mailed_elsewhere, organization, other_org
):
    """A token that answers for no invite of the account: the sign-in goes
    on as without it, names no organization, and accepts nothing."""
    account, elsewhere, _link_session, _link, _token = mailed_elsewhere
    OrganizationMembership._base_manager.filter(
        user=account, organization=organization
    ).update(is_active=False)

    response = _login(account.email, invite_token="not-the-mailed-token")

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json().get("requires_org_setup") is True
    assert "org_name" not in response.json()
    _assert_not_accepted(account, elsewhere, other_org)


@pytest.mark.integration
@pytest.mark.api
def test_a_kept_token_waits_for_the_second_factor(mailed_elsewhere, other_org):
    """With a second factor enrolled, the password step answers with the
    challenge and accepts nothing: the token is sent again once the second
    factor is done."""
    account, elsewhere, _link_session, _link, token = mailed_elsewhere
    _device, _uri, secret = create_totp_device(account)
    confirm_totp_device(account, pyotp.TOTP(secret).now())

    response = _login(account.email, invite_token=token)

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert response.json()["requires_two_factor"] is True
    _assert_not_accepted(account, elsewhere, other_org)
